import AppKit
import ApplicationServices
import AVFoundation
import Carbon
import Darwin

private let hotKeyHandler: EventHandlerUPP = { _, event, context in
    guard let event, let context else { return OSStatus(eventNotHandledErr) }
    let app = Unmanaged<DictateApp>.fromOpaque(context).takeUnretainedValue()
    switch GetEventKind(event) {
    case UInt32(kEventHotKeyPressed): app.pressFallback()
    case UInt32(kEventHotKeyReleased): app.releaseFallback()
    default: return OSStatus(eventNotHandledErr)
    }
    return noErr
}

private func request(_ command: String) throws -> String {
    func socketError() -> POSIXError { POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    let path = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".cache/dictate/dictate.sock").path
    var address = sockaddr_un()
    let bytes = Array(path.utf8CString)
    guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
        throw POSIXError(.ENAMETOOLONG)
    }
    address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
    address.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &address.sun_path) { buffer in
        bytes.withUnsafeBytes { buffer.copyBytes(from: $0) }
    }
    let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { throw socketError() }
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    var timeout = timeval(tv_sec: 30, tv_usec: 0)
    var noSignal: Int32 = 1
    guard setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout.size(ofValue: noSignal))) == 0,
          setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout.size(ofValue: timeout))) == 0 else {
        throw socketError()
    }
    let connected = withUnsafePointer(to: &address) { pointer in
        pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard connected == 0 else { throw socketError() }
    try handle.write(contentsOf: Data((command + "\n").utf8))
    return String(decoding: try handle.readToEnd() ?? Data(), as: UTF8.self)
}

private enum Status {
    case idle, listening
    case working(String), warning(String)
}

private enum SharedStatus: String {
    case ready
    case openingMicrophone = "opening_microphone"
    case recording, recognizing
    case noText = "no_text"
    case noTarget = "no_target"
    case pasteSkipped = "paste_skipped"
}

private enum RecognitionEngine: String, CaseIterable {
    case qwen, senseVoice

    var title: String { self == .qwen ? "Qwen3-ASR" : "SenseVoice" }
}

private final class DictationHUD {
    private static let height: CGFloat = 34
    private static let padding: CGFloat = 13
    private static let gap: CGFloat = 8
    private static let dotSize: CGFloat = 7
    private static var chromeWidth: CGFloat { padding * 2 + dotSize + gap }
    private let panel: NSPanel
    private let label = NSTextField(labelWithString: "")
    private let indicator = NSView()
    private var dismissal: Timer?

    init() {
        let frame = NSRect(x: 0, y: 0, width: Self.chromeWidth, height: Self.height)
        panel = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.animationBehavior = .none
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true

        let background = NSVisualEffectView(frame: frame)
        background.material = .hudWindow
        background.blendingMode = .behindWindow
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 12
        background.layer?.masksToBounds = true

        indicator.wantsLayer = true
        indicator.layer?.cornerRadius = Self.dotSize / 2
        indicator.translatesAutoresizingMaskIntoConstraints = false
        label.font = .systemFont(ofSize: 14, weight: .medium)
        label.lineBreakMode = .byTruncatingTail
        label.translatesAutoresizingMaskIntoConstraints = false
        background.addSubview(indicator)
        background.addSubview(label)
        NSLayoutConstraint.activate([
            indicator.leadingAnchor.constraint(equalTo: background.leadingAnchor, constant: Self.padding),
            indicator.widthAnchor.constraint(equalToConstant: Self.dotSize),
            indicator.heightAnchor.constraint(equalToConstant: Self.dotSize),
            indicator.centerYAnchor.constraint(equalTo: background.centerYAnchor),
            label.leadingAnchor.constraint(equalTo: indicator.trailingAnchor, constant: Self.gap),
            label.trailingAnchor.constraint(equalTo: background.trailingAnchor, constant: -Self.padding),
            label.centerYAnchor.constraint(equalTo: indicator.centerYAnchor),
        ])
        panel.contentView = background
    }

    func show(_ title: String, color: NSColor, duration: TimeInterval? = nil) {
        dismissal?.invalidate()
        dismissal = nil
        label.stringValue = title
        indicator.layer?.backgroundColor = color.cgColor
        let visible = panel.isVisible
        let mouse = NSEvent.mouseLocation
        let screen = (visible ? panel.screen : nil) ?? NSScreen.screens.first { $0.frame.contains(mouse) } ?? NSScreen.main
        guard let area = screen?.visibleFrame else { return }
        let width = min(ceil(label.intrinsicContentSize.width) + Self.chromeWidth, 280, area.width - 32)
        let frame = NSRect(x: (area.midX - width / 2).rounded(), y: area.minY + 56, width: width, height: Self.height)
        panel.setFrame(frame, display: visible)
        if !visible { panel.orderFrontRegardless() }
        if let duration {
            dismissal = Timer.scheduledTimer(withTimeInterval: duration, repeats: false) { [weak self] _ in
                self?.hide()
            }
        }
    }

    func hide() {
        dismissal?.invalidate()
        dismissal = nil
        panel.orderOut(nil)
    }
}

private struct PasteTarget {
    let pid: pid_t
    private let window: AXUIElement?

    static func capture(pid: pid_t) -> PasteTarget? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.08)
        func element(_ attribute: String) -> AXUIElement? {
            var value: CFTypeRef?
            guard AXUIElementCopyAttributeValue(app, attribute as CFString, &value) == .success,
                  let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
            return (value as! AXUIElement)
        }
        if let field = element(kAXFocusedUIElementAttribute) {
            AXUIElementSetMessagingTimeout(field, 0.08)
            var subrole: CFTypeRef?
            if AXUIElementCopyAttributeValue(field, kAXSubroleAttribute as CFString, &subrole) == .success,
               (subrole as? String) == kAXSecureTextFieldSubrole { return nil }
        }
        return PasteTarget(pid: pid, window: element(kAXFocusedWindowAttribute))
    }

    func canPasteToCurrentWindow() -> Bool {
        guard let current = Self.capture(pid: pid),
              NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { return false }
        switch (window, current.window) {
        case let (original?, now?): return CFEqual(original, now)
        case (nil, nil): return true
        default: return false
        }
    }
}

private final class DictateApp: NSObject, NSApplicationDelegate, NSMenuItemValidation {
    private static let accessibilityHint = "Allow Dictate in Accessibility. If already allowed, quit and reopen Dictate."
    private var statusItem: NSStatusItem!
    private lazy var hud = DictationHUD()
    private lazy var appIcon = Bundle.main.url(forResource: "Dictate", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) } ?? NSWorkspace.shared.icon(forFile: Bundle.main.bundlePath)
    private var hotKey: EventHotKeyRef?
    private var handler: EventHandlerRef?
    private var fnItem: NSMenuItem!
    private var fnMonitor: Any?
    private var fnEnabled: Bool { !UserDefaults.standard.bool(forKey: "FnDisabled") }
    private var fnDown = false
    private var fnRecording = false
    private let queue = DispatchQueue(label: "dictate.socket")
    private var target: PasteTarget?
    private var busy = false
    private var restoringClipboard = false
    private var daemon: Process?
    private var daemonReady = false
    private var restartOnExit = false
    private let qwenInstalled = Bundle.main.object(forInfoDictionaryKey: "DictateHasQwen") as? Bool ?? false
    private var selectedEngine: RecognitionEngine {
        guard qwenInstalled else { return .senseVoice }
        return UserDefaults.standard.string(forKey: "RecognitionEngine")
            .flatMap(RecognitionEngine.init(rawValue:)) ?? .qwen
    }
    private var canSwitchEngine: Bool { target == nil && !busy && !restartOnExit }
    private let logURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/Dictate.log")
    private lazy var statusMessages: [String: String] = {
        if let script = Bundle.main.object(forInfoDictionaryKey: "DictateScript") as? String {
            let url = URL(fileURLWithPath: script).deletingLastPathComponent().appendingPathComponent("status-text.json")
            if let data = try? Data(contentsOf: url), let messages = try? JSONDecoder().decode([String: String].self, from: data) {
                return messages
            }
        }
        self.logEvent("Shared status text unavailable")
        return [:]
    }()
    private let logTimestamp: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        logEvent("Application started")
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        show(.working("Starting"))
        let menu = NSMenu()
        fnItem = menu.addItem(withTitle: "Enable Fn Push-to-Talk", action: #selector(toggleFn), keyEquivalent: "")
        fnItem.target = self
        let fallback = menu.addItem(withTitle: "Hold ⌥Space to dictate", action: nil, keyEquivalent: "")
        if qwenInstalled {
            let engines = NSMenu()
            for engine in RecognitionEngine.allCases {
                let item = engines.addItem(withTitle: engine.title, action: #selector(selectEngine(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = engine.rawValue
            }
            menu.addItem(withTitle: "Recognition Engine", action: nil, keyEquivalent: "").submenu = engines
        }
        menu.addItem(.separator())
        let permission = menu.addItem(withTitle: "Request Accessibility Access", action: #selector(requestAccess), keyEquivalent: "")
        permission.target = self
        let log = menu.addItem(withTitle: "Open Log", action: #selector(openLog), keyEquivalent: "")
        log.target = self
        let restart = menu.addItem(withTitle: "Restart Recognition", action: #selector(restartRecognition), keyEquivalent: "")
        restart.target = self
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Dictate", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        statusItem.menu = menu

        var events = [kEventHotKeyPressed, kEventHotKeyReleased].map {
            EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32($0))
        }
        let installed = InstallEventHandler(GetApplicationEventTarget(), hotKeyHandler, events.count, &events,
                                           Unmanaged.passUnretained(self).toOpaque(), &handler)
        let id = EventHotKeyID(signature: 0x44494354, id: 1)
        if installed != noErr || RegisterEventHotKey(UInt32(kVK_Space), UInt32(optionKey), id,
                                                      GetApplicationEventTarget(), 0, &hotKey) != noErr {
            fallback.title = "⌥Space unavailable"
        }
        if fnEnabled { enableFn() }
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            DispatchQueue.main.async {
                if granted { self.startDaemon() }
                else { self.show(.warning("Allow microphone access")) }
            }
        }
    }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        if item.action == #selector(selectEngine(_:)) {
            item.state = (item.representedObject as? String) == selectedEngine.rawValue ? .on : .off
            return canSwitchEngine
        }
        return true
    }

    @objc private func selectEngine(_ item: NSMenuItem) {
        guard qwenInstalled, canSwitchEngine, let value = item.representedObject as? String,
              let engine = RecognitionEngine(rawValue: value), engine != selectedEngine else { return }
        UserDefaults.standard.set(engine.rawValue, forKey: "RecognitionEngine")
        logEvent("Selected engine: \(engine.title)")
        restartRecognition()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        restoringClipboard ? .terminateCancel : .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        logEvent("Application exiting")
        if let hotKey { UnregisterEventHotKey(hotKey) }
        if let handler { RemoveEventHandler(handler) }
        if let fnMonitor { NSEvent.removeMonitor(fnMonitor) }
        let process = daemon
        daemon = nil
        if let process, process.isRunning { process.terminate() }
    }

    private func enableFn() {
        guard AXIsProcessTrusted() else {
            fnItem.title = "Enable Fn (Accessibility…)"
            return
        }
        fnMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.flagsChanged, .keyDown]) { [weak self] event in
            self?.handleFn(event)
        }
        fnItem.title = fnMonitor == nil ? "Retry Fn Push-to-Talk" : "Disable Fn Push-to-Talk"
    }

    @objc private func toggleFn() {
        if let monitor = fnMonitor {
            cancelFn()
            fnDown = false
            NSEvent.removeMonitor(monitor)
            fnMonitor = nil
            UserDefaults.standard.set(true, forKey: "FnDisabled")
            fnItem.title = "Enable Fn Push-to-Talk"
        } else {
            UserDefaults.standard.set(false, forKey: "FnDisabled")
            if !AXIsProcessTrusted() { requestAccess() }
            enableFn()
        }
        if daemonReady, !busy, target == nil { show(idleStatus) }
    }

    private func handleFn(_ event: NSEvent) {
        guard event.type == .flagsChanged else { cancelFn(); return }
        let down = event.modifierFlags.contains(.function)
        guard down != fnDown else {
            if event.keyCode != UInt16(kVK_Function) { cancelFn() }
            return
        }
        fnDown = down
        if down {
            let modifiers: NSEvent.ModifierFlags = [.shift, .control, .option, .command]
            if event.modifierFlags.intersection(modifiers).isEmpty { fnRecording = press() }
        } else if fnRecording {
            fnRecording = false
            release()
        }
    }

    private func cancelFn() {
        guard fnRecording else { return }
        fnRecording = false
        release(discard: true)
    }

    @objc private func restartRecognition() {
        guard !restartOnExit else { return }
        logEvent("Restarting recognition")
        hud.show("Restarting recognition", color: .systemBlue, duration: 2)
        resetRecognition()
        if let daemon {
            restartOnExit = true
            show(.working("Restarting"))
            if daemon.isRunning { daemon.terminate() }
        } else {
            startDaemon()
        }
    }

    private func resetRecognition() {
        daemonReady = false
        target = nil
        fnDown = false
        fnRecording = false
        busy = restoringClipboard
    }

    private func startDaemon() {
        guard daemon == nil else { return }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            show(.warning("Allow microphone access"))
            return
        }
        guard let python = Bundle.main.object(forInfoDictionaryKey: "DictatePython") as? String,
              let script = Bundle.main.object(forInfoDictionaryKey: "DictateScript") as? String else {
            show(.warning("Run the installer"))
            return
        }
        guard let frameworks = Bundle.main.privateFrameworksURL,
              FileManager.default.fileExists(atPath: frameworks.appendingPathComponent("libportaudio.dylib").path) else {
            show(.warning("Missing PortAudio; run the installer"))
            return
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = [script, selectedEngine == .qwen ? "--qwen" : "--sensevoice"]
        let app = ProcessInfo.processInfo
        var environment = app.environment
        environment["DICTATE_OWNER_PID"] = String(app.processIdentifier)
        environment["PATH"] = ["/opt/homebrew/bin", "/usr/local/bin", environment["PATH"] ?? "/usr/bin:/bin"]
            .joined(separator: ":")
        if let modelDir = Bundle.main.object(forInfoDictionaryKey: "DictateModelDir") as? String {
            environment["SENSEVOICE_MODEL_DIR"] = modelDir
        }
        environment["DICTATE_PORTAUDIO_DIR"] = frameworks.path
        environment["DYLD_LIBRARY_PATH"] = [frameworks.path, environment["DYLD_LIBRARY_PATH"]]
            .compactMap { $0 }.joined(separator: ":")
        process.environment = environment
        process.terminationHandler = { [weak self] process in
            DispatchQueue.main.async {
                guard let self, self.daemon === process else { return }
                // Retry a daemon that had been ready, but do not loop on startup failures.
                let restart = self.daemonReady || self.restartOnExit
                let wasActive = self.target != nil || self.busy || self.restartOnExit
                self.logEvent("Backend \(process.processIdentifier) exited (\(process.terminationReason), status \(process.terminationStatus)); restart=\(restart)")
                self.daemon = nil
                self.restartOnExit = false
                self.resetRecognition()
                if restart {
                    if wasActive { self.hud.show("Restarting recognition", color: .systemBlue, duration: 2) }
                    self.startDaemon()
                } else {
                    self.hud.hide()
                    self.show(.warning("Stopped; see log"))
                }
            }
        }
        do {
            let log = try openLogForAppend()
            defer { try? log.close() }
            process.standardOutput = log
            process.standardError = log
            try process.run()
            daemon = process
            logEvent("Backend \(process.processIdentifier) launched")
            show(.working("Loading \(selectedEngine.title)"))
            waitForDaemon(process)
        } catch {
            logEvent("Backend launch failed: \(error.localizedDescription)")
            show(.warning("Could not start"))
        }
    }

    private func waitForDaemon(_ process: Process) {
        queue.asyncAfter(deadline: .now() + 0.5) {
            guard process.isRunning else { return }
            let ready = (try? request("ping mac")) == String(process.processIdentifier)
            DispatchQueue.main.async {
                guard self.daemon === process, process.isRunning, !self.restartOnExit else { return }
                if ready {
                    self.logEvent("Backend \(process.processIdentifier) ready")
                    self.daemonReady = true
                    if self.fnEnabled, self.fnMonitor == nil { self.enableFn() }
                    self.show(self.idleStatus)
                } else {
                    self.waitForDaemon(process)
                }
            }
        }
    }

    private func openLogForAppend() throws -> FileHandle {
        try FileManager.default.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        // The app and backend have separate descriptors for the same log.
        let fd = Darwin.open(logURL.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, mode_t(0o600))
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    private func logEvent(_ message: String) {
        let line = "\(logTimestamp.string(from: Date())) [app \(ProcessInfo.processInfo.processIdentifier)] \(message)"
        do {
            let log = try openLogForAppend()
            defer { try? log.close() }
            try log.write(contentsOf: Data((line + "\n").utf8))
        } catch {
            NSLog("%@", line)
        }
    }

    @objc private func openLog() {
        NSWorkspace.shared.open(logURL)
    }

    @objc private func requestAccess() {
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(options)
    }

    private var idleStatus: Status {
        guard AXIsProcessTrusted() else { return .warning(Self.accessibilityHint) }
        if fnEnabled, fnMonitor == nil {
            return .warning("Fn is unavailable. Retry from the menu or quit and reopen Dictate.")
        }
        return .idle
    }

    private func statusText(_ status: SharedStatus) -> String {
        statusMessages[status.rawValue] ?? status.rawValue.replacingOccurrences(of: "_", with: " ")
    }

    private func show(_ status: Status, showHUD: Bool = false) {
        let appearance: (badge: NSColor?, detail: String)
        switch status {
        case .idle:
            appearance = (nil, statusText(.ready).replacingOccurrences(of: "{engine}", with: selectedEngine.title))
        case .listening: appearance = (.systemOrange, statusText(.recording))
        case .working(let message): appearance = (.systemBlue, message)
        case .warning(let message):
            logEvent("Warning: \(message)")
            appearance = (.systemRed, message)
        }
        let label = "Dictate: \(appearance.detail)"
        let logo = appIcon
        let artwork = NSRect(origin: .zero, size: logo.size)
            .insetBy(dx: logo.size.width * 0.03, dy: logo.size.height * 0.03)
        let image = NSImage(size: NSSize(width: 20, height: 20), flipped: false) { rect in
            logo.draw(in: rect, from: artwork, operation: .sourceOver, fraction: 1)
            if let badge = appearance.badge {
                let mark = NSRect(x: rect.maxX - 7, y: rect.minY, width: 7, height: 7)
                NSColor.white.setFill()
                NSBezierPath(ovalIn: mark).fill()
                badge.setFill()
                NSBezierPath(ovalIn: mark.insetBy(dx: 1, dy: 1)).fill()
            }
            return true
        }
        statusItem.button?.image = image
        statusItem.button?.toolTip = label
        statusItem.button?.setAccessibilityLabel(label)
        if showHUD, let badge = appearance.badge {
            hud.show(appearance.detail, color: badge)
        }
    }

    func pressFallback() {
        if !fnDown { _ = press() }
    }

    func releaseFallback() {
        if !fnRecording { release() }
    }

    private func press() -> Bool {
        guard daemonReady, !busy, target == nil, let process = daemon else {
            logEvent("Recording request ignored (ready=\(daemonReady), busy=\(busy), recording=\(target != nil))")
            if !daemonReady, daemon != nil, !restartOnExit {
                hud.show("Loading \(selectedEngine.title)", color: .systemBlue, duration: 2)
            }
            return false
        }
        guard AXIsProcessTrusted() else {
            show(.warning(Self.accessibilityHint))
            hud.show("Allow Accessibility", color: .systemRed, duration: 2)
            return false
        }
        guard let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier else {
            logEvent("Recording skipped: no foreground app")
            show(idleStatus)
            hud.show(statusText(.noTarget), color: .secondaryLabelColor, duration: 2)
            return false
        }
        guard let destination = PasteTarget.capture(pid: pid) else {
            logEvent("Recording skipped: secure input")
            show(idleStatus)
            hud.show("Select a non-secure text field", color: .secondaryLabelColor, duration: 2)
            return false
        }
        target = destination
        logEvent("Recording requested")
        show(.working(statusText(.openingMicrophone)), showHUD: true)
        queue.async {
            guard process.isRunning else { return }
            do {
                _ = try request("start mac")
                DispatchQueue.main.async {
                    guard self.daemon === process, process.isRunning, self.target != nil else { return }
                    self.show(.listening, showHUD: true)
                }
            } catch {
                DispatchQueue.main.async { self.requestFailed("start", error: error, process: process) }
            }
        }
        return true
    }

    private func release(discard: Bool = false) {
        guard let target, let process = daemon else { return }
        self.target = nil
        busy = true
        let action = discard ? "cancel" : "stop"
        logEvent("Recording \(action) requested")
        if discard {
            hud.hide()
        } else {
            show(.working(statusText(.recognizing)), showHUD: true)
        }
        queue.async {
            guard process.isRunning else { return }
            do {
                let text = try request("\(action) mac")
                DispatchQueue.main.async {
                    guard self.daemon === process, !self.restartOnExit else { return }
                    if discard { self.finish(); return }
                    if text.isEmpty {
                        self.logEvent("Backend returned no text")
                        self.finish()
                        self.hud.show(self.statusText(.noText), color: .secondaryLabelColor, duration: 1.2)
                        return
                    }
                    self.paste(text, into: target)
                }
            } catch {
                DispatchQueue.main.async { self.requestFailed(action, error: error, process: process) }
            }
        }
    }

    private func requestFailed(_ action: String, error: Error, process: Process) {
        guard daemon === process, !restartOnExit else { return }
        let detail = error as NSError
        logEvent("Socket \(action) failed (\(detail.domain) \(detail.code))")
        restartRecognition()
    }

    private func finish(_ status: Status? = nil) {
        busy = false
        hud.hide()
        if daemonReady { show(status ?? idleStatus) }
        if case .some(.warning(_)) = status {
            hud.show("Could not paste; see menu bar", color: .systemRed, duration: 2)
        }
    }

    private func skipPaste(_ reason: String, status: SharedStatus? = nil) {
        logEvent("Paste skipped: \(reason)")
        finish()
        if let status { hud.show(statusText(status), color: .secondaryLabelColor, duration: 1.2) }
    }

    private func paste(_ text: String, into target: PasteTarget) {
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == target.pid else {
            skipPaste("target app changed", status: .pasteSkipped)
            return
        }
        guard AXIsProcessTrusted() else {
            finish(.warning(Self.accessibilityHint))
            return
        }
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: false) else {
            finish(.warning("Could not create the paste shortcut"))
            return
        }
        logEvent("Preparing paste")
        let board = NSPasteboard.general
        let originalChange = board.changeCount
        var saved: [NSPasteboardItem] = []
        for item in board.pasteboardItems ?? [] {
            let copy = NSPasteboardItem()
            for type in item.types {
                guard let data = item.data(forType: type), copy.setData(data, forType: type) else {
                    finish(.warning("Clipboard unavailable"))
                    return
                }
            }
            saved.append(copy)
        }
        guard target.canPasteToCurrentWindow() else {
            skipPaste("target app or window changed, or input is secure", status: .pasteSkipped)
            return
        }
        guard board.changeCount == originalChange else {
            skipPaste("clipboard changed")
            return
        }
        let cleared = board.clearContents()
        guard board.setString(text, forType: .string) else {
            let restored = restoreClipboard(board, saved, ifUnchanged: cleared)
            finish(.warning(restored ? "Paste failed" : "Clipboard restore failed"))
            return
        }
        let pastedChange = board.changeCount
        restoringClipboard = true
        down.flags = .maskCommand
        up.flags = .maskCommand
        down.postToPid(target.pid)
        up.postToPid(target.pid)
        logEvent("Paste shortcut sent")
        hud.hide()
        // Paste events are asynchronous; macOS provides no acknowledgement that the app read the clipboard.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            self.restoringClipboard = false
            let restored = self.restoreClipboard(board, saved, ifUnchanged: pastedChange)
            self.finish(restored ? nil : .warning("Clipboard restore failed"))
        }
    }

    private func restoreClipboard(_ board: NSPasteboard, _ saved: [NSPasteboardItem], ifUnchanged change: Int) -> Bool {
        guard board.changeCount == change else {
            logEvent("Clipboard changed; skipped restore")
            return true
        }
        board.clearContents()
        return saved.isEmpty || board.writeObjects(saved)
    }
}

let application = NSApplication.shared
private let delegate = DictateApp()
application.setActivationPolicy(.accessory)
application.delegate = delegate
application.run()
