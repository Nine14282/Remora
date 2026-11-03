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
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using UnityEditor;
using UnityEditor.Compilation;
using UnityEditor.SceneManagement;
using UnityEditorInternal;
using UnityEngine;
using UnityEngine.SceneManagement;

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

        // Screenshots. A Play-mode capture outlives the domain reload that entering Play mode triggers,
        // so the pending request lives in SessionState and the result goes to ShotFile, like compile results.
        const string ShotPng = "Temp/harness-screenshot.png";
        const string ShotFile = "Temp/harness-screenshot.json";
        const string PendingShotKey = "MaybeSomeHarness.PendingShot";
        const int MaxShotWidth = 1920, MaxShotHeight = 1080;
        const double EnterPlayTimeout = 10; // seconds without entering Play mode before giving up (compile errors etc.)
        const int MaxHierarchyLines = 300;
        const int MaxAssets = 100;

        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;

        // Errors meant for the model, sent without the exception type name.
        class BridgeException : Exception { public BridgeException(string m) : base(m) { } }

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
            EditorApplication.update += TickPendingShot;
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
                catch (BridgeException e) { reply = Error(e.Message); }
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

                case "hierarchy":
                    return Text(Hierarchy());

                case "create_gameobject":
                {
                    RefuseInPlayMode();
                    if (string.IsNullOrEmpty(req.name) || req.name.Contains("/"))
                        throw new BridgeException("name must be non-empty and must not contain /");
                    Transform parent = string.IsNullOrEmpty(req.parent) ? null : FindByPath(req.parent).transform;
                    var go = new GameObject(req.name);
                    go.transform.SetParent(parent, false);
                    Undo.RegisterCreatedObjectUndo(go, "Harness: create " + req.name); // undo destroys it again
                    return Text("created " + PathOf(go.transform));
                }

                case "add_component":
                {
                    RefuseInPlayMode();
                    var go = FindByPath(req.path);
                    var type = FindComponentType(req.component);
                    if (Undo.AddComponent(go, type) == null)
                        throw new BridgeException("Unity refused to add " + type.Name + " to " + req.path + " (already has one, or it conflicts with an existing component)");
                    return Text("added " + type.Name + " to " + req.path);
                }

                case "set_property":
                {
                    RefuseInPlayMode();
                    var go = FindByPath(req.path);
                    // "GameObject" addresses the object itself: m_Name, m_TagString, m_Layer, m_IsActive
                    UnityEngine.Object target = req.component == "GameObject" ? (UnityEngine.Object)go : FindComponent(go, req.component);
                    var so = new SerializedObject(target);
                    var prop = so.FindProperty(req.property ?? "");
                    if (prop == null)
                        throw new BridgeException(target.GetType().Name + " has no property '" + req.property + "'. Its properties: " + string.Join(", ", VisibleProperties(so)));
                    SetValue(prop, req.value ?? "");
                    so.ApplyModifiedProperties(); // records Undo and marks the scene dirty
                    return Text("set " + req.path + " " + target.GetType().Name + "." + req.property + " = " + req.value);
                }

                case "delete_gameobject":
                {
                    RefuseInPlayMode();
                    var go = FindByPath(req.path);
                    int below = go.GetComponentsInChildren<Transform>(true).Length - 1;
                    string path = PathOf(go.transform);
                    Undo.DestroyObjectImmediate(go); // undoable
                    return Text("deleted " + path + (below > 0 ? " and its " + below + " child object(s)" : ""));
                }

                case "save_scene":
                {
                    RefuseInPlayMode();
                    var scene = SceneManager.GetActiveScene();
                    string target = string.IsNullOrEmpty(req.path) ? scene.path : req.path;
                    if (string.IsNullOrEmpty(target))
                        throw new BridgeException("the scene is untitled: pass a path, e.g. Assets/Scenes/Main.unity");
                    if (!target.StartsWith("Assets/") || !target.EndsWith(".unity") || target.Contains(".."))
                        throw new BridgeException("path must be under Assets/ and end in .unity");
                    if (File.Exists(target) && target != scene.path)
                        throw new BridgeException(target + " already exists and is a different scene; pick another path");
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    if (!EditorSceneManager.SaveScene(scene, target))
                        throw new BridgeException("Unity could not save the scene to " + target);
                    return Text("saved " + target);
                }

                case "find_assets":
                {
                    var paths = AssetDatabase.FindAssets(req.filter ?? "").Select(AssetDatabase.GUIDToAssetPath).Distinct().ToList();
                    if (paths.Count == 0) return Text("(no assets match)");
                    var shown = string.Join("\n", paths.Take(MaxAssets));
                    return Text(paths.Count > MaxAssets ? shown + "\n[" + (paths.Count - MaxAssets) + " more; narrow the filter]" : shown);
                }

                case "screenshot":
                {
                    int w = req.width > 0 ? Math.Min(req.width, MaxShotWidth) : 640;
                    int h = req.height > 0 ? Math.Min(req.height, MaxShotHeight) : 360;
                    if (req.play_seconds <= 0)
                        return Ok(JsonUtility.ToJson(new ShotResult { path = Capture(w, h), width = w, height = h }));
                    if (EditorApplication.isPlaying)
                        throw new BridgeException("Unity is already in Play mode; stop it first, or use play_seconds 0 to capture it as it is");
                    SessionState.SetString(PendingShotKey, JsonUtility.ToJson(new PendingShot
                    {
                        seconds = req.play_seconds, width = w, height = h, requestedAt = EditorApplication.timeSinceStartup,
                    }));
                    EditorApplication.isPlaying = true; // enters on a later frame, usually through a domain reload
                    return Ok("{}");
                }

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

        // ---------- scene (main thread) ----------

        static void RefuseInPlayMode()
        {
            if (EditorApplication.isPlayingOrWillChangePlaymode)
                throw new BridgeException("Unity is in Play mode; scene changes made now are lost when it stops");
        }

        static IEnumerable<Transform> AllTransforms()
        {
            for (int i = 0; i < SceneManager.sceneCount; i++)
            {
                var scene = SceneManager.GetSceneAt(i);
                if (!scene.isLoaded) continue;
                foreach (var root in scene.GetRootGameObjects())
                foreach (var t in root.GetComponentsInChildren<Transform>(true))
                    yield return t;
            }
        }

        static string PathOf(Transform t) => t.parent == null ? t.name : PathOf(t.parent) + "/" + t.name;

        static GameObject FindByPath(string path)
        {
            var matches = AllTransforms().Where(t => PathOf(t) == path).ToList();
            if (matches.Count == 0) throw new BridgeException("no GameObject at path '" + path + "' (paths come from list_hierarchy)");
            if (matches.Count > 1) throw new BridgeException(matches.Count + " GameObjects have the path '" + path + "'; rename one so the path is unique");
            return matches[0].gameObject;
        }

        static string Hierarchy()
        {
            var sb = new StringBuilder();
            int lines = 0;
            void Walk(Transform t, int depth)
            {
                if (lines++ == MaxHierarchyLines) sb.AppendLine("[stopped at " + MaxHierarchyLines + " GameObjects]");
                if (lines > MaxHierarchyLines) return;
                var comps = t.GetComponents<Component>().Select(c => c == null ? "Missing script" : c.GetType().Name);
                sb.Append(' ', depth * 2).Append(t.name).Append(" [").Append(string.Join(", ", comps)).Append("] pos ")
                  .Append(t.localPosition.ToString())
                  .Append(t.gameObject.CompareTag("Untagged") ? "" : " tag " + t.gameObject.tag)
                  .Append(t.gameObject.layer == 0 ? "" : " layer " + LayerMask.LayerToName(t.gameObject.layer))
                  .AppendLine(t.gameObject.activeSelf ? "" : " (inactive)");
                foreach (Transform child in t) Walk(child, depth + 1);
            }
            for (int i = 0; i < SceneManager.sceneCount; i++)
            {
                var scene = SceneManager.GetSceneAt(i);
                if (!scene.isLoaded) continue;
                sb.AppendLine("scene " + (scene.name == "" ? "(untitled)" : scene.name) + (scene.isDirty ? " (unsaved changes)" : ""));
                foreach (var root in scene.GetRootGameObjects()) Walk(root.transform, 1);
            }
            return sb.ToString().TrimEnd();
        }

        static Type FindComponentType(string name)
        {
            var all = TypeCache.GetTypesDerivedFrom<Component>().Where(t => !t.IsAbstract && !t.IsGenericType).ToList();
            var found = all.Where(t => t.FullName == name).ToList();
            if (found.Count == 0) found = all.Where(t => t.Name == name).ToList();
            if (found.Count == 0) throw new BridgeException("unknown component type '" + name + "' (a script must compile before it can be added)");
            if (found.Count > 1) throw new BridgeException("'" + name + "' is ambiguous; use the full name: " + string.Join(", ", found.Select(t => t.FullName)));
            return found[0];
        }

        static Component FindComponent(GameObject go, string name)
        {
            var comps = go.GetComponents<Component>().Where(c => c != null && (c.GetType().Name == name || c.GetType().FullName == name)).ToList();
            if (comps.Count == 0)
                throw new BridgeException(go.name + " has no " + name + ". It has: " + string.Join(", ", go.GetComponents<Component>().Where(c => c != null).Select(c => c.GetType().Name)));
            if (comps.Count > 1) throw new BridgeException(go.name + " has " + comps.Count + " " + name + " components; can't tell which one to set");
            return comps[0];
        }

        static IEnumerable<string> VisibleProperties(SerializedObject so)
        {
            var it = so.GetIterator();
            for (bool enter = true; it.NextVisible(enter); enter = false)
                yield return it.propertyPath + " (" + it.propertyType + ")";
        }

        static void SetValue(SerializedProperty p, string v)
        {
            try
            {
                switch (p.propertyType)
                {
                    case SerializedPropertyType.Integer: p.longValue = p.propertyPath == "m_Layer" ? ParseLayer(v) : long.Parse(v, Inv); break;
                    case SerializedPropertyType.Float: p.doubleValue = double.Parse(v, Inv); break;
                    case SerializedPropertyType.Boolean: p.boolValue = bool.Parse(v); break;
                    case SerializedPropertyType.String:
                        if (p.propertyPath == "m_TagString" && !InternalEditorUtility.tags.Contains(v))
                            throw new BridgeException("no tag '" + v + "'. Tags: " + string.Join(", ", InternalEditorUtility.tags));
                        p.stringValue = v;
                        break;
                    case SerializedPropertyType.Enum:
                        int idx = Array.IndexOf(p.enumNames, v);
                        if (idx < 0) idx = Array.IndexOf(p.enumDisplayNames, v);
                        if (idx < 0 && !int.TryParse(v, out idx))
                            throw new BridgeException("'" + v + "' is not one of: " + string.Join(", ", p.enumNames));
                        p.enumValueIndex = idx;
                        break;
                    case SerializedPropertyType.Color: p.colorValue = ParseColor(v); break;
                    case SerializedPropertyType.Vector2: var f2 = Floats(v, 2); p.vector2Value = new Vector2(f2[0], f2[1]); break;
                    case SerializedPropertyType.Vector3: var f3 = Floats(v, 3); p.vector3Value = new Vector3(f3[0], f3[1], f3[2]); break;
                    case SerializedPropertyType.Vector4: var f4 = Floats(v, 4); p.vector4Value = new Vector4(f4[0], f4[1], f4[2], f4[3]); break;
                    case SerializedPropertyType.Quaternion: var e = Floats(v, 3); p.quaternionValue = Quaternion.Euler(e[0], e[1], e[2]); break;
                    case SerializedPropertyType.ObjectReference: SetReference(p, v); break;
                    default: throw new BridgeException("can't set " + p.propertyType + " properties yet");
                }
            }
            catch (FormatException) { throw new BridgeException("'" + v + "' is not a valid " + p.propertyType + " value"); }
            catch (OverflowException) { throw new BridgeException("'" + v + "' is out of range for " + p.propertyType); }
        }

        static long ParseLayer(string v)
        {
            if (long.TryParse(v, NumberStyles.Integer, Inv, out var n)) return n;
            int layer = LayerMask.NameToLayer(v);
            if (layer < 0) throw new BridgeException("no layer '" + v + "'");
            return layer;
        }

        static float[] Floats(string v, int n)
        {
            var parts = v.Trim('(', ')', ' ').Split(',');
            if (parts.Length != n) throw new BridgeException("expected " + n + " comma-separated numbers, got '" + v + "'");
            return parts.Select(s => float.Parse(s.Trim(), Inv)).ToArray();
        }

        static Color ParseColor(string v)
        {
            if (ColorUtility.TryParseHtmlString(v.Trim(), out var c)) return c; // "red", "#FF0000", "#FF000080"
            var f = v.Split(',').Length == 3 ? Floats(v, 3).Append(1f).ToArray() : Floats(v, 4);
            return new Color(f[0], f[1], f[2], f[3]);
        }

        // value: an asset path, "scene:<GameObject path>" for an object in the open scene, or ""/"null" to clear.
        static void SetReference(SerializedProperty p, string v)
        {
            if (v == "" || v == "null") { p.objectReferenceValue = null; return; }
            string type = p.type.StartsWith("PPtr<") ? p.type.Substring(5, p.type.Length - 6).TrimStart('$') : "";
            if (v.StartsWith("scene:"))
            {
                var go = FindByPath(v.Substring("scene:".Length));
                UnityEngine.Object obj;
                if (type == "GameObject") obj = go;
                else
                {
                    Type componentType;
                    try { componentType = FindComponentType(type); }
                    catch (BridgeException) { throw new BridgeException(p.propertyPath + " holds a " + type + ", which a scene object can't fill (use an asset path from find_assets)"); }
                    obj = go.GetComponent(componentType);
                }
                if (obj == null) throw new BridgeException(go.name + " has no " + type + " component");
                p.objectReferenceValue = obj;
                if (p.objectReferenceValue != obj) throw new BridgeException(p.propertyPath + " can't hold a " + type);
                return;
            }
            var assets = AssetDatabase.LoadAllAssetsAtPath(v).Where(a => a != null).ToList();
            if (assets.Count == 0) throw new BridgeException("no asset at '" + v + "' (find paths with find_assets)");
            var pick = assets.FirstOrDefault(a => a.GetType().Name == type) ?? AssetDatabase.LoadMainAssetAtPath(v);
            p.objectReferenceValue = pick;
            if (p.objectReferenceValue != pick) // Unity silently nulls a reference of the wrong type
                throw new BridgeException(p.propertyPath + " needs a " + type + "; '" + v + "' contains: " + string.Join(", ", assets.Select(a => a.GetType().Name).Distinct()));
        }

        // ---------- screenshots (main thread) ----------

        // ponytail: Camera.Render into a RenderTexture, so no Game view is needed. If URP renders it blank, use RenderPipeline.SubmitRenderRequest.
        static string Capture(int w, int h)
        {
            var cam = Camera.main != null ? Camera.main : Camera.allCamerasCount > 0 ? Camera.allCameras[0] : null;
            if (cam == null) throw new BridgeException("no enabled camera in the scene to take a screenshot with");
            var rt = RenderTexture.GetTemporary(w, h, 24, RenderTextureFormat.ARGB32, RenderTextureReadWrite.sRGB);
            var prevTarget = cam.targetTexture;
            var prevActive = RenderTexture.active;
            try
            {
                cam.targetTexture = rt;
                cam.Render();
                RenderTexture.active = rt;
                var tex = new Texture2D(w, h, TextureFormat.RGB24, false);
                tex.ReadPixels(new Rect(0, 0, w, h), 0, 0);
                tex.Apply();
                Directory.CreateDirectory("Temp");
                File.WriteAllBytes(ShotPng, tex.EncodeToPNG());
                UnityEngine.Object.DestroyImmediate(tex);
            }
            finally
            {
                cam.targetTexture = prevTarget;
                RenderTexture.active = prevActive;
                RenderTexture.ReleaseTemporary(rt);
            }
            return ShotPng;
        }

        // Runs every editor frame; does nothing unless a Play-mode screenshot is pending.
        static void TickPendingShot()
        {
            string json = SessionState.GetString(PendingShotKey, "");
            if (json == "") return;
            var shot = JsonUtility.FromJson<PendingShot>(json);
            double now = EditorApplication.timeSinceStartup;
            if (!EditorApplication.isPlaying)
            {
                if (!EditorApplication.isPlayingOrWillChangePlaymode && now - shot.requestedAt > EnterPlayTimeout)
                    FinishShot(shot, null, "Unity did not enter Play mode (fix compile errors first; see console)");
                return;
            }
            if (shot.playStartedAt == 0)
            {
                shot.playStartedAt = now;
                SessionState.SetString(PendingShotKey, JsonUtility.ToJson(shot));
                return;
            }
            if (now - shot.playStartedAt < shot.seconds) return;
            string path = null, error = null;
            try { path = Capture(shot.width, shot.height); }
            catch (Exception e) { error = e.Message; }
            FinishShot(shot, path, error);
            EditorApplication.isPlaying = false; // exiting reloads the domain again; the client waits for the bridge
        }

        static void FinishShot(PendingShot shot, string path, string error)
        {
            SessionState.EraseString(PendingShotKey);
            LogEntry[] logs; // the exit reload clears the log buffer, so hand over what this Play session logged
            lock (Logs) logs = Logs.Skip(Math.Max(0, Logs.Count - DefaultLogCount)).ToArray();
            var result = new ShotResult
            {
                finishedAtTicks = DateTime.UtcNow.Ticks, path = path, width = shot.width, height = shot.height,
                error = error, logs = logs,
            };
            try { File.WriteAllText(ShotFile, JsonUtility.ToJson(result)); }
            catch (Exception e) { Debug.LogError("[HarnessBridge] could not write screenshot result: " + e.Message); }
        }

        // ---------- helpers ----------

        static string Text(string text) => Ok(JsonUtility.ToJson(new TextReply { text = text }));

        static string Ok(string dataJson) => "{\"ok\":true,\"data\":" + dataJson + "}";

        static string Error(string message) => JsonUtility.ToJson(new ErrorReply { ok = false, error = message });

        static string FirstLines(string text, int n)
        {
            if (string.IsNullOrEmpty(text)) return "";
            var lines = text.Split('\n');
            return string.Join("\n", lines, 0, Math.Min(n, lines.Length)).TrimEnd();
        }

        // ---------- JSON shapes (JsonUtility needs [Serializable] classes with public fields) ----------

        [Serializable] class Request
        {
            public string cmd; public int count;
            public string name, parent, path, component, property, value, filter;
            public int play_seconds, width, height;
        }
        [Serializable] class TextReply { public string text; }
        [Serializable] class PendingShot { public int seconds, width, height; public double requestedAt, playStartedAt; }
        [Serializable] class ShotResult { public long finishedAtTicks; public string path, error; public int width, height; public LogEntry[] logs; }
        [Serializable] class ErrorReply { public bool ok; public string error; }
        [Serializable] class PortInfo { public int port; public int pid; }
        [Serializable] class PingInfo { public string unityVersion; public string projectPath; public bool isCompiling; public bool isPlaying; }
        [Serializable] class LogEntry { public string type; public string message; public string stack; }
        [Serializable] class LogList { public LogEntry[] entries; }
        [Serializable] class CompileMessage { public string type; public string file; public int line; public int column; public string message; }
        [Serializable] class CompileResult { public long finishedAtTicks; public CompileMessage[] messages; }
    }
}
