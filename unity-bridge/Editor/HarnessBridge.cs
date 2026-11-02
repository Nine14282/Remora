// Localhost bridge for the MaybeSomeHarness CLI agent.
//
// Protocol: one request per TCP connection. The client sends one JSON line
// {"cmd": "...", ...}, the bridge answers one JSON line
// {"ok": true, "data": {...}} or {"ok": false, "error": "..."}, then closes.
//
// The listener port changes on every domain reload; it is written to
// Temp/harness-bridge.json (deleted before each reload). Compile results are
// written to Temp/harness-compile.json, because a successful compile triggers a
// domain reload that kills this code before it could answer over the socket.
//
// Lives in its own Editor-only assembly, so compile errors in the user's
// scripts don't stop the bridge from loading.

using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using UnityEditor;
using UnityEditor.Compilation;
using UnityEngine;

namespace MaybeSomeHarness.Bridge
{
    [InitializeOnLoad]
    static class HarnessBridge
    {
        const string PortFile = "Temp/harness-bridge.json";
        const string CompileFile = "Temp/harness-compile.json";
        const int MaxLogs = 500;
        const int DefaultLogCount = 50;
        const int MainThreadTimeoutMs = 30000;
        const int ReadTimeoutMs = 10000;

        static readonly UTF8Encoding Utf8 = new UTF8Encoding(false);
        static readonly ConcurrentQueue<Action> MainThreadQueue = new ConcurrentQueue<Action>();
        static readonly List<LogEntry> Logs = new List<LogEntry>();               // guarded by lock(Logs)
        static readonly List<CompileMessage> CompileMessages = new List<CompileMessage>(); // main thread only
        static TcpListener listener;

        static HarnessBridge()
        {
            // Asset import workers (separate headless processes) load Editor assemblies too.
            // Without this they'd overwrite the port file with a listener that never drains its queue.
            if (AssetDatabase.IsAssetImportWorkerProcess()) return;
            Application.logMessageReceivedThreaded += OnLog;
            CompilationPipeline.compilationStarted += _ => CompileMessages.Clear();
            CompilationPipeline.assemblyCompilationFinished += OnAssemblyCompiled;
            CompilationPipeline.compilationFinished += _ => WriteCompileResult();
            EditorApplication.update += DrainMainThreadQueue;
            AssemblyReloadEvents.beforeAssemblyReload += Stop;
            EditorApplication.quitting += Stop;
            Start();
        }

        // ---------- socket ----------

        static void Start()
        {
            try
            {
                listener = new TcpListener(IPAddress.Loopback, 0);
                listener.Start();
                var info = new PortInfo
                {
                    port = ((IPEndPoint)listener.LocalEndpoint).Port,
                    pid = System.Diagnostics.Process.GetCurrentProcess().Id,
                };
                Directory.CreateDirectory("Temp");
                File.WriteAllText(PortFile, JsonUtility.ToJson(info));
                new Thread(AcceptLoop) { IsBackground = true, Name = "HarnessBridge" }.Start(listener);
            }
            catch (Exception e)
            {
                Debug.LogError("[HarnessBridge] failed to start: " + e);
            }
        }

        static void Stop()
        {
            try { File.Delete(PortFile); } catch (Exception) { }
            try { listener?.Stop(); } catch (Exception) { }
            listener = null;
        }

        static void AcceptLoop(object state)
        {
            var l = (TcpListener)state;
            while (true)
            {
                TcpClient client;
                try { client = l.AcceptTcpClient(); }
                catch (Exception) { return; } // listener stopped: domain reload or quit
                ThreadPool.QueueUserWorkItem(_ => Handle(client));
            }
        }

        static void Handle(TcpClient client)
        {
            using (client)
            {
                try
                {
                    var stream = client.GetStream();
                    stream.ReadTimeout = ReadTimeoutMs;
                    string line = new StreamReader(stream, Utf8).ReadLine();
                    string reply = line == null ? Error("empty request") : RunOnMainThread(line);
                    var bytes = Utf8.GetBytes(reply + "\n");
                    stream.Write(bytes, 0, bytes.Length);
                }
                catch (Exception) { } // client went away; nothing to answer
            }
        }

        // The Unity API is main-thread only: queue the work and wait for EditorApplication.update to run it.
        static string RunOnMainThread(string line)
        {
            string reply = null;
            var done = new ManualResetEventSlim(false);
            MainThreadQueue.Enqueue(() =>
            {
                try { reply = Dispatch(line); }
                catch (Exception e) { reply = Error(e.GetType().Name + ": " + e.Message); }
                finally { done.Set(); }
            });
            if (!done.Wait(MainThreadTimeoutMs))
                return Error("Unity main thread is busy (importing, compiling, a modal dialog, or the editor is throttled in the background)");
            return reply;
        }

        static void DrainMainThreadQueue()
        {
            while (MainThreadQueue.TryDequeue(out var action)) action();
        }

        // ---------- commands (main thread) ----------

        static string Dispatch(string line)
        {
            Request req;
            try { req = JsonUtility.FromJson<Request>(line); }
            catch (Exception e) { return Error("bad request JSON: " + e.Message); }
            if (req == null || string.IsNullOrEmpty(req.cmd)) return Error("missing cmd");

            switch (req.cmd)
            {
                case "ping":
                    return Ok(JsonUtility.ToJson(new PingInfo
                    {
                        unityVersion = Application.unityVersion,
                        projectPath = Directory.GetCurrentDirectory(),
                        isCompiling = EditorApplication.isCompiling,
                        isPlaying = EditorApplication.isPlaying,
                    }));

                case "compile":
                    // Import changed files, then force a script compile. Results arrive via CompileFile.
                    AssetDatabase.Refresh();
                    CompilationPipeline.RequestScriptCompilation();
                    return Ok("{}");

                case "console":
                    int count = req.count > 0 ? req.count : DefaultLogCount;
                    LogEntry[] entries;
                    lock (Logs) entries = Logs.GetRange(Math.Max(0, Logs.Count - count), Math.Min(count, Logs.Count)).ToArray();
                    return Ok(JsonUtility.ToJson(new LogList { entries = entries }));

                default:
                    return Error("unknown cmd: " + req.cmd);
            }
        }

        // ---------- event handlers ----------

        // ponytail: in-memory buffer, so logs from before the last domain reload are lost. Persist to Temp/ if that matters.
        static void OnLog(string message, string stackTrace, LogType type)
        {
            var entry = new LogEntry { type = type.ToString(), message = message, stack = FirstLines(stackTrace, 3) };
            lock (Logs)
            {
                Logs.Add(entry);
                if (Logs.Count > MaxLogs) Logs.RemoveRange(0, Logs.Count - MaxLogs);
            }
        }

        static void OnAssemblyCompiled(string assembly, CompilerMessage[] messages)
        {
            foreach (var m in messages)
            {
                CompileMessages.Add(new CompileMessage
                {
                    type = m.type == CompilerMessageType.Error ? "error" : m.type == CompilerMessageType.Warning ? "warning" : "info",
                    file = m.file,
                    line = m.line,
                    column = m.column,
                    message = m.message,
                });
            }
        }

        static void WriteCompileResult()
        {
            var result = new CompileResult { finishedAtTicks = DateTime.UtcNow.Ticks, messages = CompileMessages.ToArray() };
            try { File.WriteAllText(CompileFile, JsonUtility.ToJson(result)); } // client retries on a half-written file
            catch (Exception e) { Debug.LogError("[HarnessBridge] could not write compile result: " + e.Message); }
        }

        // ---------- helpers ----------

        static string Ok(string dataJson) => "{\"ok\":true,\"data\":" + dataJson + "}";

        static string Error(string message) => JsonUtility.ToJson(new ErrorReply { ok = false, error = message });

        static string FirstLines(string text, int n)
        {
            if (string.IsNullOrEmpty(text)) return "";
            var lines = text.Split('\n');
            return string.Join("\n", lines, 0, Math.Min(n, lines.Length)).TrimEnd();
        }

        // ---------- JSON shapes (JsonUtility needs [Serializable] classes with public fields) ----------

        [Serializable] class Request { public string cmd; public int count; }
        [Serializable] class ErrorReply { public bool ok; public string error; }
        [Serializable] class PortInfo { public int port; public int pid; }
        [Serializable] class PingInfo { public string unityVersion; public string projectPath; public bool isCompiling; public bool isPlaying; }
        [Serializable] class LogEntry { public string type; public string message; public string stack; }
        [Serializable] class LogList { public LogEntry[] entries; }
        [Serializable] class CompileMessage { public string type; public string file; public int line; public int column; public string message; }
        [Serializable] class CompileResult { public long finishedAtTicks; public CompileMessage[] messages; }
    }
}
