import Cocoa
import SwiftUI
import Combine
import WebKit

// MARK: - Service Controller

struct SpawnError: Error {
    let message: String
}

enum ServiceState: Equatable {
    case stopped
    case starting
    case running(pid: Int32)
    case stopping
    case error(String)

    var isRunning: Bool {
        if case .running = self { return true }
        return false
    }

    var isBusy: Bool {
        switch self {
        case .starting, .stopping: return true
        default: return false
        }
    }
}

struct ServerEndpoint {
    let scheme: String
    let host: String
    let port: Int

    var openHost: String {
        (host == "0.0.0.0" || host == "::" || host.isEmpty) ? "localhost" : host
    }

    var baseURL: URL {
        URL(string: "\(scheme)://\(openHost):\(port)")!
    }

    var liveURL: URL {
        URL(string: "\(scheme)://\(openHost):\(port)/live")!
    }

    var liveAutoStartURL: URL {
        URL(string: "\(scheme)://\(openHost):\(port)/live?autostart=1")!
    }
}

@MainActor
final class TingjiServiceManager: ObservableObject {
    @Published var state: ServiceState = .stopped
    @Published var endpoint: ServerEndpoint = ServerEndpoint(scheme: "http", host: "0.0.0.0", port: 8000)
    @Published var lastMessage: String?

    let projectDir: String
    private var pollTimer: Timer?
    private let fileManager = FileManager.default

    init(projectDir: String) {
        self.projectDir = projectDir
        self.endpoint = Self.readEndpoint(projectDir: projectDir)
        refreshStatus()
        startPolling()
    }

    private var pidFileURL: URL {
        URL(fileURLWithPath: projectDir).appendingPathComponent("logs/tingji.pid")
    }

    private var logFileURL: URL {
        URL(fileURLWithPath: projectDir).appendingPathComponent("logs/tingji.out")
    }

    // 独立安装包只更新 runtime，配置、模型和会议仍保存在原数据目录。
    nonisolated private static var packagedRuntime: URL? {
        guard Bundle.main.object(forInfoDictionaryKey: "YajiStandalone") as? Bool == true else {
            return nil
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/YajiMeeting/runtime")
    }

    private var serverExecutablePath: String {
        if let runtime = Self.packagedRuntime {
            return runtime.appendingPathComponent("python/bin/python3.11").path
        }
        return URL(fileURLWithPath: projectDir).appendingPathComponent(".venv/bin/uvicorn").path
    }

    func startPolling() {
        pollTimer?.invalidate()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.refreshStatus()
            }
        }
    }

    func refreshStatus() {
        if state.isBusy { return }
        endpoint = Self.readEndpoint(projectDir: projectDir)

        if let pid = readRunningPid() {
            state = .running(pid: pid)
            lastMessage = nil
            return
        }

        let port = endpoint.port
        Task { [weak self] in
            let externalPid = await Task.detached {
                Self.findListeningTingjiPid(port: port)
            }.value
            guard let self = self, !self.state.isBusy else { return }
            if let pid = externalPid {
                self.state = .running(pid: pid)
                self.lastMessage = nil
            } else {
                if case .error = self.state {
                    // 保留错误提示直到下次操作
                } else {
                    self.state = .stopped
                }
            }
        }
    }

    func toggleService() {
        guard !state.isBusy else { return }
        if state.isRunning {
            stopService()
        } else {
            startService()
        }
    }

    func startService(onReady: (@MainActor () -> Void)? = nil) {
        guard !state.isBusy else { return }
        endpoint = Self.readEndpoint(projectDir: projectDir)

        if let pid = readRunningPid() {
            state = .running(pid: pid)
            onReady?()
            return
        }

        state = .starting
        lastMessage = nil

        let projectDir = self.projectDir
        let uvicornPath = self.serverExecutablePath
        let pidURL = self.pidFileURL
        let logURL = self.logFileURL
        let currentEndpoint = self.endpoint

        Task { [weak self] in
            let result = await Task.detached {
                Self.spawnUvicorn(
                    projectDir: projectDir,
                    uvicornPath: uvicornPath,
                    pidURL: pidURL,
                    logURL: logURL,
                    endpoint: currentEndpoint
                )
            }.value

            switch result {
            case .failure(let err):
                self?.state = .error(err.message)
                self?.lastMessage = err.message
            case .success(let pid):
                let (alive, ready, tail) = await Task.detached { () -> (Bool, Bool, String?) in
                    var isReady = false
                    for _ in 0..<30 {
                        try? await Task.sleep(nanoseconds: 500_000_000)
                        if kill(pid, 0) != 0 {
                            break
                        }
                        if await Self.checkPortReady(port: currentEndpoint.port) {
                            isReady = true
                            break
                        }
                    }
                    let stillAlive = (kill(pid, 0) == 0)
                    if stillAlive {
                        return (true, isReady, nil)
                    } else {
                        let lastLine = Self.readLastLogLine(logURL: logURL) ?? "启动后异常退出，请查看日志"
                        try? FileManager.default.removeItem(at: pidURL)
                        return (false, false, lastLine)
                    }
                }.value

                guard let self = self else { return }
                if alive {
                    self.state = .running(pid: pid)
                    self.lastMessage = ready ? nil : "进程已启动，端口初始化中"
                    onReady?()
                } else {
                    let msg = tail ?? "启动失败"
                    self.state = .error(msg)
                    self.lastMessage = msg
                }
            }
        }
    }

    func stopService(completion: (() -> Void)? = nil) {
        guard !state.isBusy else {
            completion?()
            return
        }

        let knownPid: Int32? = {
            if case .running(let p) = state { return p }
            return readRunningPid()
        }()

        state = .stopping
        lastMessage = nil

        let pidURL = self.pidFileURL
        let port = self.endpoint.port

        Task { [weak self] in
            await Task.detached {
                var candidates: Set<Int32> = []
                if let p = knownPid { candidates.insert(p) }
                if let filePid = Self.readPidFile(pidURL: pidURL) { candidates.insert(filePid) }
                if let listenPid = Self.findListeningTingjiPid(port: port) { candidates.insert(listenPid) }

                // P0-14: 发送信号前严格校验进程命令行，杜绝旧 PID 被系统复用后误杀无关进程
                let pidsToKill = candidates.filter { $0 > 1 && Self.isTingjiProcess(pid: $0) }

                for pid in pidsToKill {
                    kill(pid, SIGTERM)
                }

                for _ in 0..<15 {
                    let anyAlive = pidsToKill.contains { kill($0, 0) == 0 && Self.isTingjiProcess(pid: $0) }
                    if !anyAlive { break }
                    try? await Task.sleep(nanoseconds: 200_000_000)
                }

                for pid in pidsToKill where kill(pid, 0) == 0 && Self.isTingjiProcess(pid: pid) {
                    kill(pid, SIGKILL)
                }

                try? FileManager.default.removeItem(at: pidURL)
            }.value

            self?.state = .stopped
            self?.lastMessage = nil
            completion?()
        }
    }

    func openInExternalBrowser(_ url: URL) {
        if state.isRunning {
            NSWorkspace.shared.open(url)
        } else {
            startService {
                NSWorkspace.shared.open(url)
            }
        }
    }

    func openLogFile() {
        if !fileManager.fileExists(atPath: logFileURL.path) {
            try? fileManager.createDirectory(at: logFileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            fileManager.createFile(atPath: logFileURL.path, contents: Data())
        }
        NSWorkspace.shared.open(logFileURL)
    }

    func openProjectFolder() {
        NSWorkspace.shared.open(URL(fileURLWithPath: projectDir))
    }

    // MARK: - Helpers

    private func readRunningPid() -> Int32? {
        guard let pid = Self.readPidFile(pidURL: pidFileURL) else { return nil }
        if pid > 1 && kill(pid, 0) == 0 && Self.isTingjiProcess(pid: pid) {
            return pid
        }
        return nil
    }

    nonisolated private static func readPidFile(pidURL: URL) -> Int32? {
        guard let text = try? String(contentsOf: pidURL, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines),
              let pid = Int32(text),
              pid > 1 else {
            return nil
        }
        return pid
    }

    nonisolated private static func readLastLogLine(logURL: URL) -> String? {
        guard let content = try? String(contentsOf: logURL, encoding: .utf8) else { return nil }
        let lines = content
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        return lines.last
    }

    nonisolated private static func readEndpoint(projectDir: String) -> ServerEndpoint {
        let configURL = URL(fileURLWithPath: projectDir).appendingPathComponent("config.yaml")
        guard let content = try? String(contentsOf: configURL, encoding: .utf8) else {
            return ServerEndpoint(scheme: "http", host: "0.0.0.0", port: 8000)
        }

        var inServer = false
        var inSSL = false
        var host = "0.0.0.0"
        var port = 8000
        var sslEnabled = false

        for rawLine in content.components(separatedBy: .newlines) {
            let line = rawLine.components(separatedBy: "#").first ?? ""
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty { continue }

            let indent = line.prefix { $0 == " " }.count
            if indent == 0 {
                inServer = (trimmed == "server:")
                inSSL = false
                continue
            }
            guard inServer else { continue }

            if indent == 2 {
                inSSL = (trimmed == "ssl:")
                if trimmed.hasPrefix("host:") {
                    host = trimmed.replacingOccurrences(of: "host:", with: "")
                        .trimmingCharacters(in: CharacterSet.whitespaces.union(CharacterSet(charactersIn: "\"'")))
                } else if trimmed.hasPrefix("port:") {
                    let pStr = trimmed.replacingOccurrences(of: "port:", with: "")
                        .trimmingCharacters(in: .whitespaces)
                    if let p = Int(pStr) { port = p }
                }
            } else if indent >= 4 && inSSL {
                if trimmed.hasPrefix("enabled:") {
                    let val = trimmed.replacingOccurrences(of: "enabled:", with: "")
                        .trimmingCharacters(in: .whitespaces).lowercased()
                    sslEnabled = (val == "true" || val == "yes" || val == "1")
                }
            }
        }

        return ServerEndpoint(scheme: sslEnabled ? "https" : "http", host: host, port: port)
    }

    nonisolated private static func spawnUvicorn(
        projectDir: String,
        uvicornPath: String,
        pidURL: URL,
        logURL: URL,
        endpoint: ServerEndpoint
    ) -> Result<Int32, SpawnError> {
        let fm = FileManager.default
        let runtime = packagedRuntime
        guard fm.isExecutableFile(atPath: uvicornPath) else {
            let message = runtime == nil ? "未找到 .venv 环境，请先在项目目录执行 ./run.sh"
                                         : "伢记运行环境不完整，请重新运行安装器。"
            return .failure(SpawnError(message: message))
        }

        let configURL = URL(fileURLWithPath: projectDir).appendingPathComponent("config.yaml")
        let exampleURL = (runtime ?? URL(fileURLWithPath: projectDir)).appendingPathComponent("config.yaml.example")
        if !fm.fileExists(atPath: configURL.path), fm.fileExists(atPath: exampleURL.path) {
            try? fm.copyItem(at: exampleURL, to: configURL)
        }

        let logsDir = logURL.deletingLastPathComponent()
        try? fm.createDirectory(at: logsDir, withIntermediateDirectories: true)
        if !fm.fileExists(atPath: logURL.path) {
            fm.createFile(atPath: logURL.path, contents: Data())
        }

        var args = [uvicornPath]
        var environment = ProcessInfo.processInfo.environment
        if let runtime {
            args += ["-I", "-B", "-m", "uvicorn", "--app-dir", runtime.path]
            environment["PATH"] = runtime.appendingPathComponent("bin").path + ":/usr/bin:/bin:/usr/sbin:/sbin"
            environment["YAJI_CONFIG"] = configURL.path
            if fm.fileExists(atPath: projectDir + "/.env") {
                args += ["--env-file", projectDir + "/.env"]
            }
        } else {
            let path = environment["PATH"] ?? ""
            environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(NSHomeDirectory())/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:\(path)"
        }
        args += ["app.main:app", "--host", endpoint.host, "--port", String(endpoint.port), "--workers", "1"]
        if endpoint.scheme == "https" {
            let certPath = URL(fileURLWithPath: projectDir).appendingPathComponent("certs/cert.pem").path
            let keyPath = URL(fileURLWithPath: projectDir).appendingPathComponent("certs/key.pem").path
            if fm.fileExists(atPath: certPath) && fm.fileExists(atPath: keyPath) {
                args += ["--ssl-keyfile", keyPath, "--ssl-certfile", certPath]
            }
        }

        // 以独立参数传递路径和配置值，兼容中文、空格及特殊字符。
        let cmd = """
        if [ "$0" = "source" ] && [ -f .env ]; then set -a; source .env; set +a; fi
        /usr/bin/nohup "$@" >> logs/tingji.out 2>&1 < /dev/null &
        PID=$!
        echo "$PID" > logs/tingji.pid
        echo "$PID"
        """

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.currentDirectoryURL = URL(fileURLWithPath: projectDir)
        proc.environment = environment
        proc.arguments = ["-c", cmd, runtime == nil ? "source" : "standalone"] + args
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe

        do {
            try proc.run()
            proc.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let output = String(data: data, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            if proc.terminationStatus == 0, let pidLine = output.components(separatedBy: .newlines).last, let pid = Int32(pidLine) {
                return .success(pid)
            }
            return .failure(SpawnError(message: output.isEmpty ? "启动失败" : output))
        } catch {
            return .failure(SpawnError(message: error.localizedDescription))
        }
    }

    nonisolated private static func checkPortReady(port: Int) async -> Bool {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
        proc.arguments = ["-nP", "-iTCP:\(port)", "-sTCP:LISTEN", "-t"]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            proc.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let out = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return !out.isEmpty
        } catch {
            return false
        }
    }

    nonisolated private static func findListeningTingjiPid(port: Int) -> Int32? {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
        proc.arguments = ["-nP", "-iTCP:\(port)", "-sTCP:LISTEN", "-t"]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            proc.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let out = String(data: data, encoding: .utf8) ?? ""
            for line in out.components(separatedBy: .newlines) {
                let t = line.trimmingCharacters(in: .whitespaces)
                if let pid = Int32(t), pid > 1 {
                    if isTingjiProcess(pid: pid) {
                        return pid
                    }
                }
            }
        } catch {}
        return nil
    }

    nonisolated private static func isTingjiProcess(pid: Int32) -> Bool {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/ps")
        proc.arguments = ["-p", "\(pid)", "-o", "command="]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            proc.waitUntilExit()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            let out = String(data: data, encoding: .utf8) ?? ""
            return out.contains("uvicorn") && out.contains("app.main")
        } catch {
            return false
        }
    }
}

// MARK: - Embedded Native Main Window (WKWebView)

// 在原生鼠标事件中起拖，避免网页异步回调到达时按下事件已经结束。
@MainActor
private final class MeetingWindow: NSWindow {
    var dragRegion: (left: CGFloat, right: CGFloat, width: CGFloat)?

    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown, let r = dragRegion, let view = contentView,
           abs(view.bounds.width - r.width) < 2 {
            let point = view.convert(event.locationInWindow, from: nil)
            let top = view.isFlipped ? point.y : view.bounds.height - point.y
            if top >= 0, top < 30, point.x >= max(80, r.left), point.x < r.right {
                if event.clickCount == 2 {
                    performZoom(nil)
                } else if event.clickCount == 1 {
                    performDrag(with: event)
                }
                return
            }
        }
        super.sendEvent(event)
    }
}

enum MainWindowMode {
    case companion  // 腾讯会议右侧伴生窄栏（396px 贴右 + 置顶）
    case full       // 会后宽屏双栏复盘（1220x820 居中）
}

@MainActor
final class TingjiMainWindowController: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, WKScriptMessageHandler {
    private let manager: TingjiServiceManager
    private var window: NSWindow?
    private var webView: WKWebView?
    private var downloadDestinations: [ObjectIdentifier: URL] = [:]
    private var layoutMode: MainWindowMode = .full
    private var isPinned: Bool = false
    private var audioCapturer = NativeAudioCapturer()

    init(manager: TingjiServiceManager) {
        self.manager = manager
        super.init()
    }

    func open(url: URL, mode: MainWindowMode? = nil) {
        let isFirstOpen = (window == nil)
        let win = ensureWindow()
        if let targetMode = mode {
            applyLayoutMode(targetMode, animated: !isFirstOpen)
        }
        NSApp.activate(ignoringOtherApps: true)
        win.makeKeyAndOrderFront(nil)

        if manager.state.isRunning {
            let wantsAutoLive = url.path.hasPrefix("/live") && (url.query?.contains("autostart=1") == true)
            if wantsAutoLive, let wv = webView, let curPath = wv.url?.path, curPath.hasPrefix("/live") {
                // 若当前已在实时页：录音中仅前置窗口不打断，空闲则直接触发开录避免重载闪烁
                wv.evaluateJavaScript("window.__yajiTriggerAutoStart ? window.__yajiTriggerAutoStart() : 'reload'") { [weak self] res, _ in
                    if let status = res as? String, status == "already_recording" || status == "started" {
                        return
                    }
                    self?.load(url: url)
                }
            } else {
                load(url: url)
            }
        } else {
            showStartingPlaceholder()
            manager.startService { [weak self] in
                self?.load(url: url)
            }
        }
    }

    func applyLayoutMode(_ mode: MainWindowMode, animated: Bool = true) {
        layoutMode = mode
        guard let win = window else { return }
        let screen = win.screen ?? NSScreen.main
        let vf = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        let targetFrame: NSRect
        switch mode {
        case .companion:
            let w: CGFloat = min(396, max(360, vf.width - 24))
            let pad: CGFloat = 12
            let h = min(vf.height - pad * 2, max(520, vf.height - pad * 2))
            targetFrame = NSRect(x: vf.maxX - w - pad, y: vf.minY + pad, width: w, height: h)
            isPinned = true
            win.title = "伢记 · 会议伴生"
        case .full:
            let w = min(1220, max(360, vf.width - 48))
            let h = min(820, max(520, vf.height - 48))
            targetFrame = NSRect(
                x: vf.midX - w / 2,
                y: vf.midY - h / 2,
                width: w,
                height: h
            )
            isPinned = false
            win.title = "伢记 · 小伢儿的会议助手"
        }

        win.level = isPinned ? .floating : .normal
        win.setFrame(targetFrame, display: true, animate: animated)
        syncWindowStateToWeb()
    }

    func toggleLayoutMode() {
        applyLayoutMode(layoutMode == .companion ? .full : .companion, animated: true)
    }

    func togglePin() {
        isPinned.toggle()
        window?.level = isPinned ? .floating : .normal
        syncWindowStateToWeb()
    }

    private func syncWindowStateToWeb() {
        let modeStr = (layoutMode == .companion) ? "companion" : "full"
        let pinStr = isPinned ? "true" : "false"
        webView?.evaluateJavaScript(
            "window.__tingjiWindowState = { mode: '\(modeStr)', pinned: \(pinStr) }; window.__onTingjiWindowState && window.__onTingjiWindowState(window.__tingjiWindowState);",
            completionHandler: nil
        )
    }

    func reload() {
        webView?.reload()
    }

    func closeIfOpen() {
        audioCapturer.stop()
        window?.orderOut(nil)
    }

    func windowWillClose(_ notification: Notification) {
        audioCapturer.stop()
    }

    func windowDidResize(_ notification: Notification) {
        guard let win = window else { return }
        let inferred: MainWindowMode = (win.frame.width <= 520) ? .companion : .full
        if inferred != layoutMode {
            layoutMode = inferred
            syncWindowStateToWeb()
        }
    }

    private func ensureWindow() -> NSWindow {
        if let existing = window {
            return existing
        }

        let rect = NSRect(x: 0, y: 0, width: 1200, height: 800)
        let win = MeetingWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.title = "伢记 · 小伢儿的会议助手"
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.isMovableByWindowBackground = false
        win.minSize = NSSize(width: 360, height: 520)
        win.isReleasedWhenClosed = false
        win.delegate = self
        win.collectionBehavior = [.fullScreenAuxiliary]
        win.center()

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        config.mediaTypesRequiringUserActionForPlayback = []
        let userContent = WKUserContentController()
        userContent.add(self, name: "tingjiAudio")
        userContent.add(self, name: "tingjiWindow")
        let bridgeScript = WKUserScript(
            source: "window.__tingjiNativeAudio = true; window.__tingjiFrameless = true; window.__yajiNativeDrag = true;",
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        userContent.addUserScript(bridgeScript)
        config.userContentController = userContent

        let wv = WKWebView(frame: win.contentView?.bounds ?? rect, configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.allowsBackForwardNavigationGestures = true
        win.contentView = wv

        self.window = win
        self.webView = wv
        return win
    }

    private func load(url: URL) {
        webView?.load(URLRequest(url: url))
    }

    private func showStartingPlaceholder() {
        let html = """
        <!doctype html>
        <html lang="zh-CN">
        <head>
          <meta charset="utf-8" />
          <style>
            :root { color-scheme: light dark; }
            body {
              margin: 0; height: 100vh; display: flex; flex-direction: column;
              align-items: center; justify-content: center; gap: 14px;
              font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
              background: transparent; color: #555;
            }
            @media (prefers-color-scheme: dark) { body { color: #ccc; } }
            .spinner {
              width: 30px; height: 30px; border-radius: 50%;
              border: 3px solid rgba(40, 130, 245, 0.22);
              border-top-color: #2882f5;
              animation: spin 0.85s linear infinite;
            }
            @keyframes spin { to { transform: rotate(360deg); } }
            .title { font-size: 15px; font-weight: 600; }
            .sub { font-size: 12.5px; opacity: 0.7; }
          </style>
        </head>
        <body>
          <div class="spinner"></div>
          <div class="title">正在启动本机伢记服务…</div>
          <div class="sub">全程本地运行，不依赖在线网站</div>
        </body>
        </html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, preferences: WKWebpagePreferences, decisionHandler: @escaping @MainActor (WKNavigationActionPolicy, WKWebpagePreferences) -> Void) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download, preferences)
            return
        }
        if let url = navigationAction.request.url,
           let host = url.host,
           host != "localhost" && host != "127.0.0.1" && host != manager.endpoint.openHost && url.scheme?.hasPrefix("http") == true {
            // 外部链接交由系统浏览器打开
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel, preferences)
            return
        }
        decisionHandler(.allow, preferences)
    }

    // MARK: - WKScriptMessageHandler (原生音频采集 + 无壳窗口桥接)

    private func isAllowedBridgeOrigin(_ frameInfo: WKFrameInfo) -> Bool {
        guard frameInfo.isMainFrame else { return false }
        let host = frameInfo.securityOrigin.host.lowercased()
        let openHost = manager.endpoint.openHost.lowercased()
        return host == "localhost" || host == "127.0.0.1" || host == openHost
    }

    private func jsStringLiteral(_ str: String) -> String {
        if let data = try? JSONSerialization.data(withJSONObject: [str], options: []),
           let json = String(data: data, encoding: .utf8),
           json.count >= 2 {
            // Strip surrounding [ and ] to get a valid JSON string literal
            return String(json.dropFirst().dropLast())
        }
        let escaped = str
            .replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
            .replacingOccurrences(of: "\n", with: " ")
        return "\"\(escaped)\""
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        // P0-15: 校验主框架与本机来源，禁止外部或子 frame 调用原生音频/窗口桥接
        guard isAllowedBridgeOrigin(message.frameInfo) else { return }
        guard let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }

        if message.name == "tingjiWindow" {
            switch action {
            case "dragRegion":
                if let win = window as? MeetingWindow,
                   let left = body["left"] as? Double, let right = body["right"] as? Double,
                   let width = body["width"] as? Double {
                    win.dragRegion = (CGFloat(left), CGFloat(right), CGFloat(width))
                }
            case "doubleClickTitlebar":
                window?.performZoom(nil)
                syncWindowStateToWeb()
            case "toggleMode":
                toggleLayoutMode()
            case "togglePin":
                togglePin()
            case "syncState":
                syncWindowStateToWeb()
            default:
                break
            }
            return
        }

        guard message.name == "tingjiAudio" else { return }

        if action == "start" {
            let modeStr = (body["mode"] as? String) ?? "both"
            let mode = CaptureMode(rawValue: modeStr) ?? .both
            let attemptId = (body["attemptId"] as? Int) ?? 0
            // ScreenCaptureKit 异步停录。续录使用独立缓冲，旧设备回调不能写入新段。
            audioCapturer.stop()
            audioCapturer = NativeAudioCapturer()
            audioCapturer.start(
                mode: mode,
                onChunk: { [weak self] data, sysPeak, micPeak in
                    let b64 = data.base64EncodedString()
                    let sp = String(format: "%.3f", sysPeak)
                    let mp = String(format: "%.3f", micPeak)
                    DispatchQueue.main.async {
                        self?.webView?.evaluateJavaScript(
                            "window.__onNativeAudioChunk && window.__onNativeAudioChunk('\(b64)', \(sp), \(mp), \(attemptId));",
                            completionHandler: nil
                        )
                    }
                },
                onError: { [weak self] errMsg, needsPerm in
                    DispatchQueue.main.async {
                        guard let self = self else { return }
                        let lit = self.jsStringLiteral(errMsg)
                        self.webView?.evaluateJavaScript(
                            "window.__onNativeAudioError && window.__onNativeAudioError(\(lit), \(needsPerm ? "true" : "false"), \(attemptId));",
                            completionHandler: nil
                        )
                    }
                },
                onStarted: { [weak self] in
                    DispatchQueue.main.async {
                        self?.webView?.evaluateJavaScript(
                            "window.__onNativeAudioStarted && window.__onNativeAudioStarted('\(mode.rawValue)', \(attemptId));",
                            completionHandler: nil
                        )
                    }
                }
            )
        } else if action == "stop" {
            audioCapturer.stop()
        } else if action == "openScreenPermission" {
            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
                NSWorkspace.shared.open(url)
            }
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse, decisionHandler: @escaping @MainActor (WKNavigationResponsePolicy) -> Void) {
        if let httpResponse = navigationResponse.response as? HTTPURLResponse,
           let disp = httpResponse.value(forHTTPHeaderField: "Content-Disposition"),
           disp.lowercased().contains("attachment") {
            decisionHandler(.download)
            return
        }
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        // 离开 /live 页面时自动停止原生采集，防止空转
        if let path = webView.url?.path, !path.hasPrefix("/live") {
            audioCapturer.stop()
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        syncWindowStateToWeb()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        let html = """
        <!doctype html>
        <html lang="zh-CN">
        <head><meta charset="utf-8" /><style>
          :root { color-scheme: light dark; }
          body { margin: 0; height: 100vh; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; font-family: -apple-system, sans-serif; color: #666; }
          @media (prefers-color-scheme: dark) { body { color: #ccc; } }
          .title { font-size: 16px; font-weight: 600; }
          .desc { font-size: 13px; opacity: 0.78; max-width: 420px; text-align: center; }
        </style></head>
        <body>
          <div class="title">本地伢记服务未连接</div>
          <div class="desc">请先点击桌面组件的「开启伢记」，然后按 Cmd+R 刷新。</div>
        </body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    // MARK: - WKDownloadDelegate

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping @MainActor (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        panel.canCreateDirectories = true

        let handleChoice: (NSApplication.ModalResponse) -> Void = { [weak self] resp in
            if resp == .OK, let dest = panel.url {
                try? FileManager.default.removeItem(at: dest)
                self?.downloadDestinations[ObjectIdentifier(download)] = dest
                completionHandler(dest)
            } else {
                completionHandler(nil)
            }
        }

        if let win = window {
            panel.beginSheetModal(for: win, completionHandler: handleChoice)
        } else {
            handleChoice(panel.runModal())
        }
    }

    func downloadDidFinish(_ download: WKDownload) {
        let key = ObjectIdentifier(download)
        if let dest = downloadDestinations.removeValue(forKey: key) {
            NSWorkspace.shared.activateFileViewerSelecting([dest])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        downloadDestinations.removeValue(forKey: ObjectIdentifier(download))
    }

    // MARK: - WKUIDelegate (文件上传 / 麦克风授权 / 原生弹窗)

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.prompt = "选择音频"

        let finish: (NSApplication.ModalResponse) -> Void = { resp in
            completionHandler(resp == .OK ? panel.urls : nil)
        }

        if let win = window {
            panel.beginSheetModal(for: win, completionHandler: finish)
        } else {
            finish(panel.runModal())
        }
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin, initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType, decisionHandler: @escaping @MainActor (WKPermissionDecision) -> Void) {
        if origin.host == "localhost" || origin.host == "127.0.0.1" || origin.host == manager.endpoint.openHost {
            decisionHandler(.grant)
        } else {
            decisionHandler(.prompt)
        }
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            webView.load(URLRequest(url: url))
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor () -> Void) {
        let alert = NSAlert()
        alert.messageText = "伢记提示"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        if let win = window {
            alert.beginSheetModal(for: win) { _ in completionHandler() }
        } else {
            alert.runModal()
            completionHandler()
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "请确认"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        if let win = window {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn)
            }
        } else {
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        if let win = window {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn ? input.stringValue : nil)
            }
        } else {
            completionHandler(alert.runModal() == .alertFirstButtonReturn ? input.stringValue : nil)
        }
    }
}

// MARK: - Placement Mode & LaunchAgent Manager

enum WidgetPlacementMode: String {
    case desktop = "desktop"    // 贴在桌面壁纸层（类似 macOS 桌面小组件，不挡窗口）
    case floating = "floating"  // 始终悬浮置顶

    var displayName: String {
        switch self {
        case .desktop: return "贴在桌面"
        case .floating: return "悬浮置顶"
        }
    }
}

enum LaunchAgentManager {
    static let label = "local.yaji.meeting"

    static var plistURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(label).plist")
    }

    static var isEnabled: Bool {
        FileManager.default.fileExists(atPath: plistURL.path)
    }

    static func installedExecutablePath() -> String {
        let standardPath = "/Applications/伢记.app/Contents/MacOS/TingjiWidget"
        if FileManager.default.isExecutableFile(atPath: standardPath) {
            return standardPath
        }
        return Bundle.main.executablePath ?? standardPath
    }

    @discardableResult
    static func setEnabled(_ enabled: Bool) -> Bool {
        let fm = FileManager.default
        if enabled {
            let dir = plistURL.deletingLastPathComponent()
            try? fm.createDirectory(at: dir, withIntermediateDirectories: true)
            let execPath = installedExecutablePath()
            let plist: [String: Any] = [
                "Label": label,
                "ProgramArguments": [execPath],
                "RunAtLoad": true,
                "KeepAlive": ["Crashed": true],
                "LimitLoadToSessionType": "Aqua",
                "ProcessType": "Interactive",
            ]
            guard let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) else {
                return false
            }
            do {
                try data.write(to: plistURL, options: .atomic)
                return true
            } catch {
                return false
            }
        } else {
            if fm.fileExists(atPath: plistURL.path) {
                try? fm.removeItem(at: plistURL)
            }
            return true
        }
    }
}

// MARK: - SwiftUI Widget View

struct VisualEffectBackground: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .hudWindow
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.state = .active
        view.wantsLayer = true
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
    }
}

struct WidgetCardView: View {
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject var manager: TingjiServiceManager
    var placementMode: WidgetPlacementMode
    var autoStartEnabled: Bool
    var onOpenHome: () -> Void
    var onOpenLive: () -> Void
    var onTogglePlacement: () -> Void
    var onResetPosition: () -> Void
    var onToggleAutoStart: () -> Void
    var onHide: () -> Void

    private var primaryBg: Color {
        colorScheme == .dark
            ? Color(red: 0.96, green: 0.96, blue: 0.97)
            : Color(red: 0.09, green: 0.09, blue: 0.11)
    }

    private var primaryFg: Color {
        colorScheme == .dark
            ? Color(red: 0.07, green: 0.07, blue: 0.09)
            : Color.white
    }

    private var statusColor: Color {
        switch manager.state {
        case .running: return Color(red: 0.09, green: 0.64, blue: 0.29)
        case .starting, .stopping: return Color(red: 0.85, green: 0.47, blue: 0.02)
        case .error: return Color(red: 0.86, green: 0.15, blue: 0.15)
        case .stopped: return Color.secondary.opacity(0.55)
        }
    }

    private var statusSubtitle: String {
        switch manager.state {
        case .running:
            return "运行中 · :\(manager.endpoint.port)"
        case .starting:
            return "正在启动本地引擎…"
        case .stopping:
            return "正在停止服务…"
        case .stopped:
            return "待机中 · 点击自动启动"
        case .error:
            return "启动异常，点击查看日志"
        }
    }

    var body: some View {
        ZStack {
            VisualEffectBackground(material: .popover, blendingMode: .behindWindow)

            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    ZStack {
                        Circle()
                            .fill(statusColor.opacity(0.22))
                            .frame(width: 24, height: 24)
                        Circle()
                            .fill(statusColor)
                            .frame(width: 9, height: 9)
                    }

                    VStack(alignment: .leading, spacing: 1) {
                        Text("伢记 · 会议助手")
                            .font(.system(size: 13.5, weight: .semibold))
                            .foregroundColor(.primary)
                        Text(statusSubtitle)
                            .font(.system(size: 11, weight: .regular))
                            .foregroundColor(.secondary)
                            .lineLimit(1)
                            .onTapGesture {
                                if case .error = manager.state {
                                    manager.openLogFile()
                                }
                            }
                    }

                    Spacer(minLength: 4)

                    HStack(spacing: 5) {
                        if manager.state.isRunning || manager.state == .stopping {
                            Button(action: { manager.stopService() }) {
                                Image(systemName: "power")
                                    .font(.system(size: 10.5, weight: .medium))
                                    .foregroundColor(.secondary)
                                    .frame(width: 24, height: 24)
                                    .background(
                                        RoundedRectangle(cornerRadius: 6, style: .continuous)
                                            .fill(Color.primary.opacity(0.04))
                                    )
                                    .overlay(
                                        RoundedRectangle(cornerRadius: 6, style: .continuous)
                                            .strokeBorder(Color.primary.opacity(0.08), lineWidth: 0.8)
                                    )
                            }
                            .buttonStyle(.plain)
                            .disabled(manager.state.isBusy)
                            .help("停止本地后台服务")
                        }

                        Button(action: onTogglePlacement) {
                            Image(systemName: placementMode == .floating ? "pin.fill" : "pin")
                                .font(.system(size: 10.5, weight: .medium))
                                .foregroundColor(placementMode == .floating ? .primary : .secondary)
                                .frame(width: 24, height: 24)
                                .background(
                                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                                        .fill(Color.primary.opacity(placementMode == .floating ? 0.10 : 0.04))
                                )
                                .overlay(
                                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                                        .strokeBorder(Color.primary.opacity(placementMode == .floating ? 0.16 : 0.08), lineWidth: 0.8)
                                )
                        }
                        .buttonStyle(.plain)
                        .help(
                            placementMode == .desktop
                                ? "当前常驻桌面壁纸层（不挡窗口）· 点击切换为悬浮置顶"
                                : "当前悬浮置顶 · 点击切回常驻桌面壁纸层"
                        )
                    }
                }

                Button(action: onOpenLive) {
                    HStack(spacing: 7) {
                        if manager.state.isBusy {
                            ProgressView()
                                .controlSize(.small)
                                .scaleEffect(0.78)
                        } else {
                            Circle()
                                .fill(Color(red: 0.29, green: 0.87, blue: 0.50))
                                .frame(width: 7, height: 7)
                        }
                        Text(manager.state == .starting ? "正在启动…" : "开始实时记录")
                            .font(.system(size: 12.5, weight: .semibold))
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: 34)
                    .foregroundColor(primaryFg)
                    .background(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .fill(primaryBg)
                    )
                }
                .buttonStyle(.plain)
                .disabled(manager.state == .stopping)

                QuickActionButton(
                    title: "历史会议",
                    systemImage: "doc.text",
                    action: onOpenHome
                )
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 13)
        }
        .frame(width: 248, height: 138)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.14), lineWidth: 1)
        )
        .contextMenu {
            Button(manager.state.isRunning ? "停止后台服务" : "仅启动后台服务") {
                manager.toggleService()
            }
            .disabled(manager.state.isBusy)
            Divider()
            Button(placementMode == .desktop ? "切换为悬浮置顶" : "切换为贴在桌面（不挡窗口）") {
                onTogglePlacement()
            }
            Button("归位到主屏右上角") {
                onResetPosition()
            }
            Button(autoStartEnabled ? "✓ 开机自动进驻桌面" : "开机自动进驻桌面") {
                onToggleAutoStart()
            }
            Divider()
            Button("暂时隐藏到顶部菜单栏") {
                onHide()
            }
            Divider()
            Button("查看运行日志") {
                manager.openLogFile()
            }
            Button("打开项目目录") {
                manager.openProjectFolder()
            }
        }
    }
}

struct QuickActionButton: View {
    let title: String
    let systemImage: String
    let action: () -> Void

    @State private var isHovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Image(systemName: systemImage)
                    .font(.system(size: 11, weight: .medium))
                Text(title)
                    .font(.system(size: 11.5, weight: .medium))
            }
            .frame(maxWidth: .infinity)
            .frame(height: 28)
            .foregroundColor(.primary.opacity(0.88))
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Color.primary.opacity(isHovered ? 0.13 : 0.06))
            )
        }
        .buttonStyle(.plain)
        .onHover { hovering in
            isHovered = hovering
        }
    }
}

// MARK: - Floating Widget Panel

final class FloatingWidgetPanel: NSPanel {
    init(contentRect: NSRect) {
        super.init(
            contentRect: contentRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isMovableByWindowBackground = true
        hidesOnDeactivate = false
        canHide = false
        isReleasedWhenClosed = false
        collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
    }

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

// MARK: - App Delegate

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private static let revealNotification = Notification.Name("local.yaji.meeting.reveal")
    private static let widgetSize = NSSize(width: 248, height: 138)

    private var manager: TingjiServiceManager!
    private var mainWindowController: TingjiMainWindowController!
    private var panel: FloatingWidgetPanel!
    private var hostingView: NSHostingView<WidgetCardView>?
    private var statusItem: NSStatusItem!
    private var cancellables = Set<AnyCancellable>()

    private let posXKey = "tingji.widget.posX"
    private let posYKey = "tingji.widget.posY"
    private let placementModeKey = "tingji.widget.placementMode"

    private var placementMode: WidgetPlacementMode {
        get {
            if let raw = UserDefaults.standard.string(forKey: placementModeKey),
               let mode = WidgetPlacementMode(rawValue: raw) {
                return mode
            }
            return .desktop
        }
        set {
            UserDefaults.standard.set(newValue.rawValue, forKey: placementModeKey)
            applyPlacementMode()
            refreshWidgetContent()
            rebuildMenu()
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // 单实例保护：若已有实例在运行，通知其显形并退出重复实例
        let myBundleId = Bundle.main.bundleIdentifier ?? "local.yaji.meeting"
        let myPid = ProcessInfo.processInfo.processIdentifier
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: myBundleId)
            .filter { $0.processIdentifier != myPid }
        if !others.isEmpty {
            DistributedNotificationCenter.default().post(name: Self.revealNotification, object: nil)
            NSApp.terminate(nil)
            return
        }

        let projectDir = Bundle.main.object(forInfoDictionaryKey: "TingjiProjectDir") as? String
            ?? ProcessInfo.processInfo.environment["TINGJI_PROJECT_DIR"]
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Tingji").path

        setupStandardMainMenu()
        manager = TingjiServiceManager(projectDir: projectDir)
        mainWindowController = TingjiMainWindowController(manager: manager)
        setupFloatingPanel()
        setupStatusItem()

        DistributedNotificationCenter.default().addObserver(
            self,
            selector: #selector(handleExternalReveal),
            name: Self.revealNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleScreenParametersChanged),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )

        manager.$state
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in
                self?.updateStatusIcon()
                self?.rebuildMenu()
            }
            .store(in: &cancellables)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        revealWidget()
        return true
    }

    @objc private func handleExternalReveal() {
        revealWidget()
    }

    @objc private func handleScreenParametersChanged() {
        ensurePanelOnScreen()
    }

    private func revealWidget() {
        ensurePanelOnScreen()
        applyPlacementMode()
        panel?.orderFront(nil)
        rebuildMenu()
    }

    // 注册基础 Edit/Window 菜单，确保内置窗口里 Cmd+C/V/X/A/Z/W/R 均生效
    private func setupStandardMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出伢记", action: #selector(menuQuitKeepService), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: "视图")
        let reloadItem = NSMenuItem(title: "刷新页面", action: #selector(menuReloadMainWindow), keyEquivalent: "r")
        reloadItem.target = self
        viewMenu.addItem(reloadItem)
        viewMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        NSApp.mainMenu = mainMenu
    }

    private func makeWidgetCardView() -> WidgetCardView {
        WidgetCardView(
            manager: manager,
            placementMode: placementMode,
            autoStartEnabled: LaunchAgentManager.isEnabled,
            onOpenHome: { [weak self] in
                guard let self = self else { return }
                self.mainWindowController.open(url: self.manager.endpoint.baseURL, mode: .full)
            },
            onOpenLive: { [weak self] in
                guard let self = self else { return }
                self.mainWindowController.open(url: self.manager.endpoint.liveAutoStartURL, mode: .companion)
            },
            onTogglePlacement: { [weak self] in
                guard let self = self else { return }
                self.placementMode = (self.placementMode == .desktop) ? .floating : .desktop
            },
            onResetPosition: { [weak self] in
                self?.menuResetPosition()
            },
            onToggleAutoStart: { [weak self] in
                self?.menuToggleAutoStart()
            },
            onHide: { [weak self] in
                self?.toggleWidgetVisibility()
            }
        )
    }

    private func refreshWidgetContent() {
        hostingView?.rootView = makeWidgetCardView()
    }

    private func setupFloatingPanel() {
        let size = Self.widgetSize
        let origin = loadSavedOrigin(for: size)
        panel = FloatingWidgetPanel(contentRect: NSRect(origin: origin, size: size))
        panel.delegate = self

        let view = NSHostingView(rootView: makeWidgetCardView())
        view.frame = NSRect(origin: .zero, size: size)
        hostingView = view
        panel.contentView = view

        applyPlacementMode()
        panel.orderFront(nil)
    }

    private func isRectVisiblyOnScreen(_ rect: NSRect) -> Bool {
        NSScreen.screens.contains { screen in
            let intersection = screen.visibleFrame.intersection(rect)
            return !intersection.isNull && intersection.width >= 60 && intersection.height >= 40
        }
    }

    private func defaultPrimaryOrigin(for size: NSSize) -> NSPoint {
        if let screen = NSScreen.screens.first ?? NSScreen.main {
            let vf = screen.visibleFrame
            return NSPoint(x: vf.maxX - size.width - 24, y: vf.maxY - size.height - 24)
        }
        return NSPoint(x: 900, y: 700)
    }

    private func loadSavedOrigin(for size: NSSize) -> NSPoint {
        let defaults = UserDefaults.standard
        if defaults.object(forKey: posXKey) != nil && defaults.object(forKey: posYKey) != nil {
            let x = defaults.double(forKey: posXKey)
            let y = defaults.double(forKey: posYKey)
            let point = NSPoint(x: x, y: y)
            let rect = NSRect(origin: point, size: size)
            if isRectVisiblyOnScreen(rect) {
                return point
            }
        }
        return defaultPrimaryOrigin(for: size)
    }

    private func ensurePanelOnScreen() {
        guard let panel = panel else { return }
        if !isRectVisiblyOnScreen(panel.frame) {
            let origin = defaultPrimaryOrigin(for: panel.frame.size)
            panel.setFrameOrigin(origin)
            UserDefaults.standard.set(origin.x, forKey: posXKey)
            UserDefaults.standard.set(origin.y, forKey: posYKey)
        }
    }

    func windowDidMove(_ notification: Notification) {
        guard (notification.object as? NSWindow) == panel, let origin = panel?.frame.origin else { return }
        UserDefaults.standard.set(origin.x, forKey: posXKey)
        UserDefaults.standard.set(origin.y, forKey: posYKey)
    }

    private func applyPlacementMode() {
        guard let panel = panel else { return }
        switch placementMode {
        case .desktop:
            let desktopWidgetLevel = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 2)
            panel.level = desktopWidgetLevel
            panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        case .floating:
            panel.level = .floating
            panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        }
        if panel.isVisible {
            panel.orderFront(nil)
        }
    }

    private func setupStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        updateStatusIcon()
        rebuildMenu()
    }

    private func updateStatusIcon() {
        guard let button = statusItem?.button else { return }
        let symbolName: String
        switch manager.state {
        case .running:
            symbolName = "waveform.circle.fill"
        case .starting, .stopping:
            symbolName = "waveform.badge.ellipsis"
        case .stopped, .error:
            symbolName = "waveform.circle"
        }

        if let image = NSImage(systemSymbolName: symbolName, accessibilityDescription: "伢记") {
            let config = NSImage.SymbolConfiguration(pointSize: 15, weight: .medium)
            let configured = image.withSymbolConfiguration(config) ?? image
            configured.isTemplate = true
            button.image = configured
        }
        button.title = manager.state.isRunning ? " 伢" : ""
    }

    private func rebuildMenu() {
        let menu = NSMenu()

        let statusText: String
        switch manager.state {
        case .running(let pid):
            statusText = "● 本机运行中 (PID \(pid) · :\(manager.endpoint.port))"
        case .starting:
            statusText = "◐ 正在启动…"
        case .stopping:
            statusText = "◐ 正在关闭…"
        case .stopped:
            statusText = "○ 已停止（\(placementMode.displayName)）"
        case .error(let msg):
            statusText = "✕ 异常: \(msg.prefix(28))"
        }

        let statusItemRow = NSMenuItem(title: statusText, action: nil, keyEquivalent: "")
        statusItemRow.isEnabled = false
        menu.addItem(statusItemRow)
        menu.addItem(.separator())

        let toggleTitle = manager.state.isRunning ? "关闭伢记服务" : "开启伢记服务"
        let toggleItem = NSMenuItem(title: toggleTitle, action: #selector(menuToggleService), keyEquivalent: "s")
        toggleItem.target = self
        toggleItem.isEnabled = !manager.state.isBusy
        menu.addItem(toggleItem)

        let openHome = NSMenuItem(title: "打开伢记（宽屏复盘）", action: #selector(menuOpenHome), keyEquivalent: "o")
        openHome.target = self
        menu.addItem(openHome)

        let openLive = NSMenuItem(title: "实时伴生记录（右侧窄栏）", action: #selector(menuOpenLive), keyEquivalent: "l")
        openLive.target = self
        menu.addItem(openLive)

        let openBrowser = NSMenuItem(title: "在外部浏览器中打开（备用）", action: #selector(menuOpenExternalBrowser), keyEquivalent: "")
        openBrowser.target = self
        menu.addItem(openBrowser)

        menu.addItem(.separator())

        let desktopModeItem = NSMenuItem(title: "贴在桌面壁纸层（不挡窗口）", action: #selector(menuSetDesktopMode), keyEquivalent: "")
        desktopModeItem.target = self
        desktopModeItem.state = (placementMode == .desktop) ? .on : .off
        menu.addItem(desktopModeItem)

        let floatingModeItem = NSMenuItem(title: "始终悬浮置顶", action: #selector(menuSetFloatingMode), keyEquivalent: "")
        floatingModeItem.target = self
        floatingModeItem.state = (placementMode == .floating) ? .on : .off
        menu.addItem(floatingModeItem)

        let visible = panel?.isVisible ?? false
        let showWidget = NSMenuItem(
            title: visible ? "暂时隐藏桌面组件" : "显示桌面组件",
            action: #selector(menuToggleWidget),
            keyEquivalent: "w"
        )
        showWidget.target = self
        menu.addItem(showWidget)

        let resetPos = NSMenuItem(title: "归位到主屏右上角", action: #selector(menuResetPosition), keyEquivalent: "")
        resetPos.target = self
        menu.addItem(resetPos)

        let autoStartItem = NSMenuItem(title: "开机自动进驻桌面", action: #selector(menuToggleAutoStart), keyEquivalent: "")
        autoStartItem.target = self
        autoStartItem.state = LaunchAgentManager.isEnabled ? .on : .off
        menu.addItem(autoStartItem)

        menu.addItem(.separator())

        let openLog = NSMenuItem(title: "查看运行日志", action: #selector(menuOpenLog), keyEquivalent: "")
        openLog.target = self
        menu.addItem(openLog)

        let openDir = NSMenuItem(title: "打开项目目录", action: #selector(menuOpenFolder), keyEquivalent: "")
        openDir.target = self
        menu.addItem(openDir)

        menu.addItem(.separator())

        let quitOnly = NSMenuItem(title: "退出桌面组件（保留后台服务）", action: #selector(menuQuitKeepService), keyEquivalent: "q")
        quitOnly.target = self
        menu.addItem(quitOnly)

        let stopAndQuit = NSMenuItem(title: "停止服务并退出桌面组件", action: #selector(menuStopAndQuit), keyEquivalent: "")
        stopAndQuit.target = self
        menu.addItem(stopAndQuit)

        statusItem.menu = menu
    }

    @objc private func menuToggleService() {
        manager.toggleService()
    }

    @objc private func menuOpenHome() {
        mainWindowController.open(url: manager.endpoint.baseURL, mode: .full)
    }

    @objc private func menuOpenLive() {
        mainWindowController.open(url: manager.endpoint.liveAutoStartURL, mode: .companion)
    }

    @objc private func menuOpenExternalBrowser() {
        manager.openInExternalBrowser(manager.endpoint.baseURL)
    }

    @objc private func menuReloadMainWindow() {
        mainWindowController.reload()
    }

    @objc private func menuToggleWidget() {
        toggleWidgetVisibility()
    }

    @objc private func menuSetDesktopMode() {
        placementMode = .desktop
        if !(panel?.isVisible ?? false) {
            revealWidget()
        }
    }

    @objc private func menuSetFloatingMode() {
        placementMode = .floating
        if !(panel?.isVisible ?? false) {
            revealWidget()
        }
    }

    @objc private func menuToggleAutoStart() {
        let target = !LaunchAgentManager.isEnabled
        let ok = LaunchAgentManager.setEnabled(target)
        if !ok {
            let alert = NSAlert()
            alert.messageText = "开机自启设置失败"
            alert.informativeText = "无法写入 \(LaunchAgentManager.plistURL.path)，请检查目录权限后重试。"
            alert.addButton(withTitle: "好")
            alert.runModal()
        }
        refreshWidgetContent()
        rebuildMenu()
    }

    @objc private func menuResetPosition() {
        UserDefaults.standard.removeObject(forKey: posXKey)
        UserDefaults.standard.removeObject(forKey: posYKey)
        if let panel = panel {
            let origin = defaultPrimaryOrigin(for: panel.frame.size)
            panel.setFrameOrigin(origin)
            UserDefaults.standard.set(origin.x, forKey: posXKey)
            UserDefaults.standard.set(origin.y, forKey: posYKey)
            applyPlacementMode()
            panel.orderFront(nil)
            rebuildMenu()
        }
    }

    @objc private func menuOpenLog() {
        manager.openLogFile()
    }

    @objc private func menuOpenFolder() {
        manager.openProjectFolder()
    }

    @objc private func menuQuitKeepService() {
        NSApp.terminate(nil)
    }

    @objc private func menuStopAndQuit() {
        mainWindowController.closeIfOpen()
        if manager.state.isRunning {
            manager.stopService {
                NSApp.terminate(nil)
            }
        } else {
            NSApp.terminate(nil)
        }
    }

    private func toggleWidgetVisibility() {
        guard let panel = panel else { return }
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            ensurePanelOnScreen()
            applyPlacementMode()
            panel.orderFront(nil)
        }
        rebuildMenu()
    }
}

// MARK: - Main Entry

@main
struct TingjiWidgetMain {
    static func main() {
        MainActor.assumeIsolated {
            let app = NSApplication.shared
            app.setActivationPolicy(.accessory)
            let delegate = AppDelegate()
            app.delegate = delegate
            app.run()
        }
    }
}
