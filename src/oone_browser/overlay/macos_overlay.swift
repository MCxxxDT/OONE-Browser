// Native macOS zero-DOM-injection dual-window overlay for OONE Browser.
// Window 1 (GlowWindow): borderless transparent click-through NSWindow ordered directly above Chrome
//   rendering luminous cyan-blue edge glow + smooth vector Agent cursor + action label pill.
// Window 2 (PillWindow): borderless non-activating NSVisualEffectView dark frosted capsule at
//   bottom-center of Chrome with clickable [接管 / 交回 Agent] and [终止任务] buttons (zero permissions!).
// Optional click-on-page auto-takeover via NSEvent.addGlobalMonitorForEvents when Accessibility/Input
// Monitoring is granted (silently skips if denied — never crashes or nags).

import AppKit
import CoreGraphics
import Foundation

// MARK: - CLI Args

struct OverlayConfig {
    var profile: String = "default"
    var dataDir: String = ""
    var cdpPort: Int = 0
    var targetPids: Set<Int32> = []
    var pythonExe: String = "/usr/bin/env"
    var infoPath: String = ""
    var token: String = ""
    var autoTakeoverOnClick: Bool = true
    var excludeFromCapture: Bool = true
}

func parseArgs() -> OverlayConfig {
    var cfg = OverlayConfig()
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        let key = args[i]
        let next = (i + 1 < args.count) ? args[i + 1] : ""
        switch key {
        case "--profile":
            cfg.profile = next; i += 2
        case "--data-dir":
            cfg.dataDir = next; i += 2
        case "--cdp-port":
            cfg.cdpPort = Int(next) ?? 0; i += 2
        case "--target-pids":
            for part in next.split(separator: ",") {
                if let p = Int32(part.trimmingCharacters(in: .whitespaces)), p > 0 {
                    cfg.targetPids.insert(p)
                }
            }
            i += 2
        case "--python":
            cfg.pythonExe = next; i += 2
        case "--info-path":
            cfg.infoPath = next; i += 2
        case "--token":
            cfg.token = next; i += 2
        case "--no-click-takeover":
            cfg.autoTakeoverOnClick = false; i += 1
        case "--allow-capture":
            cfg.excludeFromCapture = false; i += 1
        default:
            i += 1
        }
    }
    return cfg
}

// MARK: - Live State

final class OverlayRuntimeState {
    var controlStatus: String = "running" // running | paused | aborted
    var actionLabel: String = "Agent 正在控制"
    var cursorVisible: Bool = false
    var cursorCssX: CGFloat = 0
    var cursorCssY: CGFloat = 0
    var viewportW: CGFloat = 1280
    var viewportH: CGFloat = 800
    var targetWindowNumber: Int = 0
    var targetFrameTopLeft: CGRect = .zero // CG coordinates (top-left origin)
    var targetVisible: Bool = false
    var targetPids: Set<Int32> = []
    var pulsePhase: CGFloat = 0
    var lastResumeMonotonic: TimeInterval = 0
    var lastEscPressMonotonic: TimeInterval = 0
    var globalClickMonitorActive: Bool = false
}

// MARK: - Window Discovery via CoreGraphics

func findChromeWindow(pids: Set<Int32>) -> (windowNumber: Int, bounds: CGRect)? {
    guard !pids.isEmpty else { return nil }
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let list = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return nil
    }
    var best: (Int, CGRect, CGFloat)? = nil
    for item in list {
        guard let ownerPid = item[kCGWindowOwnerPID as String] as? Int32, pids.contains(ownerPid) else {
            continue
        }
        let layer = item[kCGWindowLayer as String] as? Int ?? -1
        if layer != 0 { continue }
        guard let dict = item[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: dict as CFDictionary) else {
            continue
        }
        if rect.width < 220 || rect.height < 140 { continue }
        let winNum = item[kCGWindowNumber as String] as? Int ?? 0
        let area = rect.width * rect.height
        if best == nil || area > best!.2 {
            best = (winNum, rect, area)
        }
    }
    if let found = best {
        return (found.0, found.1)
    }
    return nil
}

func primaryScreenHeight() -> CGFloat {
    return NSScreen.screens.first?.frame.height ?? 900.0
}

func cgRectToAppKit(_ cgRect: CGRect) -> NSRect {
    let sh = primaryScreenHeight()
    return NSRect(
        x: cgRect.origin.x,
        y: sh - cgRect.origin.y - cgRect.size.height,
        width: cgRect.size.width,
        height: cgRect.size.height
    )
}

// MARK: - Visual Glow + Moving Agent Cursor View

final class GlowOverlayView: NSView {
    weak var state: OverlayRuntimeState?

    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        guard let st = state, let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.clear(bounds)
        let w = bounds.width
        let h = bounds.height
        guard w > 40, h > 40 else { return }

        let isPaused = (st.controlStatus == "paused")
        let pulse = 0.85 + 0.15 * sin(st.pulsePhase)

        let baseColor: (CGFloat, CGFloat, CGFloat) = isPaused
            ? (0.96, 0.62, 0.04)  // Warm amber when user took over
            : (0.14, 0.68, 1.00)  // Electric cyan-blue when Agent active

        let glowDepth: CGFloat = isPaused ? 14.0 : 34.0
        let edgeAlpha: CGFloat = isPaused ? 0.30 : (0.50 * pulse)

        // Draw 4 smooth inward edge gradients (top, bottom, left, right)
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let cStart = CGColor(colorSpace: colorSpace, components: [baseColor.0, baseColor.1, baseColor.2, edgeAlpha])!
        let cMid = CGColor(colorSpace: colorSpace, components: [baseColor.0, baseColor.1, baseColor.2, edgeAlpha * 0.28])!
        let cEnd = CGColor(colorSpace: colorSpace, components: [baseColor.0, baseColor.1, baseColor.2, 0.0])!
        if let grad = CGGradient(colorsSpace: colorSpace, colors: [cStart, cMid, cEnd] as CFArray, locations: [0.0, 0.45, 1.0]) {
            // Top
            ctx.saveGState()
            ctx.clip(to: CGRect(x: 0, y: 0, width: w, height: glowDepth))
            ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: 0), end: CGPoint(x: 0, y: glowDepth), options: [])
            ctx.restoreGState()
            // Bottom
            ctx.saveGState()
            ctx.clip(to: CGRect(x: 0, y: h - glowDepth, width: w, height: glowDepth))
            ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: h), end: CGPoint(x: 0, y: h - glowDepth), options: [])
            ctx.restoreGState()
            // Left
            ctx.saveGState()
            ctx.clip(to: CGRect(x: 0, y: 0, width: glowDepth, height: h))
            ctx.drawLinearGradient(grad, start: CGPoint(x: 0, y: 0), end: CGPoint(x: glowDepth, y: 0), options: [])
            ctx.restoreGState()
            // Right
            ctx.saveGState()
            ctx.clip(to: CGRect(x: w - glowDepth, y: 0, width: glowDepth, height: h))
            ctx.drawLinearGradient(grad, start: CGPoint(x: w, y: 0), end: CGPoint(x: w - glowDepth, y: 0), options: [])
            ctx.restoreGState()
        }

        // Crisp 2px luminous rim
        let rimRect = bounds.insetBy(dx: 1.5, dy: 1.5)
        let rimPath = NSBezierPath(roundedRect: rimRect, xRadius: 10, yRadius: 10)
        rimPath.lineWidth = isPaused ? 2.0 : 2.5
        NSColor(red: baseColor.0, green: baseColor.1, blue: baseColor.2, alpha: isPaused ? 0.72 : 0.92).setStroke()
        rimPath.stroke()

        // Draw floating Agent cursor + status label pill when active
        if !isPaused && st.cursorVisible {
            let contentTop = max(0, h - st.viewportH)
            let cx = min(max(4, st.cursorCssX), w - 4)
            let cy = min(max(4, contentTop + st.cursorCssY), h - 4)

            // Soft cyan radial halo behind tip
            let haloColors = [
                CGColor(colorSpace: colorSpace, components: [0.22, 0.75, 1.0, 0.42])!,
                CGColor(colorSpace: colorSpace, components: [0.22, 0.75, 1.0, 0.0])!,
            ] as CFArray
            if let radial = CGGradient(colorsSpace: colorSpace, colors: haloColors, locations: [0.0, 1.0]) {
                ctx.drawRadialGradient(
                    radial,
                    startCenter: CGPoint(x: cx + 4, y: cy + 4),
                    startRadius: 1,
                    endCenter: CGPoint(x: cx + 4, y: cy + 4),
                    endRadius: 24,
                    options: []
                )
            }

            // Crisp vector arrow cursor
            let arrow = NSBezierPath()
            arrow.move(to: CGPoint(x: cx, y: cy))
            arrow.line(to: CGPoint(x: cx, y: cy + 20))
            arrow.line(to: CGPoint(x: cx + 5.2, y: cy + 15.2))
            arrow.line(to: CGPoint(x: cx + 8.8, y: cy + 22.5))
            arrow.line(to: CGPoint(x: cx + 11.4, y: cy + 21.2))
            arrow.line(to: CGPoint(x: cx + 7.8, y: cy + 14.0))
            arrow.line(to: CGPoint(x: cx + 14.5, y: cy + 14.0))
            arrow.close()

            NSColor(white: 0.08, alpha: 0.96).setFill()
            arrow.fill()
            NSColor.white.setStroke()
            arrow.lineWidth = 1.6
            arrow.stroke()

            // Floating frosted action pill beside cursor
            let label = st.actionLabel.isEmpty ? "Agent 正在操作" : st.actionLabel
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: 12, weight: .medium),
                .foregroundColor: NSColor.white,
            ]
            let textSize = (label as NSString).size(withAttributes: attrs)
            let pillW = textSize.width + 20
            let pillH: CGFloat = 26
            var px = cx + 16
            var py = cy + 12
            if px + pillW > w - 12 { px = max(12, cx - pillW - 10) }
            if py + pillH > h - 78 { py = max(12, cy - pillH - 8) }

            let pillRect = NSRect(x: px, y: py, width: pillW, height: pillH)
            let pillPath = NSBezierPath(roundedRect: pillRect, xRadius: 13, yRadius: 13)
            NSColor(red: 0.08, green: 0.10, blue: 0.16, alpha: 0.88).setFill()
            pillPath.fill()
            NSColor(red: 0.28, green: 0.72, blue: 1.0, alpha: 0.55).setStroke()
            pillPath.lineWidth = 1.0
            pillPath.stroke()

            (label as NSString).draw(
                at: NSPoint(x: px + 10, y: py + (pillH - textSize.height) / 2.0),
                withAttributes: attrs
            )
        }
    }
}

// MARK: - Interactive Bottom Control Pill Panel

final class ControlPillPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

final class ControlPillView: NSView {
    weak var state: OverlayRuntimeState?
    var onPrimaryAction: (() -> Void)?
    var onAbortAction: (() -> Void)?

    private var primaryBtnRect: NSRect = .zero
    private var abortBtnRect: NSRect = .zero

    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        guard let st = state else { return }
        let isPaused = (st.controlStatus == "paused")

        // Dark frosted capsule background
        let bgPath = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 16, yRadius: 16)
        NSColor(red: 0.07, green: 0.09, blue: 0.14, alpha: 0.92).setFill()
        bgPath.fill()
        NSColor(white: 1.0, alpha: 0.14).setStroke()
        bgPath.lineWidth = 1.0
        bgPath.stroke()

        // Status pulse dot
        let dotColor = isPaused
            ? NSColor(red: 0.96, green: 0.62, blue: 0.04, alpha: 1.0)
            : NSColor(red: 0.22, green: 0.74, blue: 0.97, alpha: 1.0)
        dotColor.setFill()
        NSBezierPath(ovalIn: NSRect(x: 18, y: 21, width: 10, height: 10)).fill()

        // Title & Subtitle
        let titleAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let subAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 11, weight: .medium),
            .foregroundColor: dotColor,
        ]
        ("OONE Agent" as NSString).draw(at: NSPoint(x: 36, y: 9), withAttributes: titleAttrs)
        let subText = isPaused ? "已由您接管（等待交回）" : "Agent 正在控制"
        (subText as NSString).draw(at: NSPoint(x: 36, y: 27), withAttributes: subAttrs)

        // Buttons on right
        let abortW: CGFloat = 76
        let primaryW: CGFloat = isPaused ? 86 : 62
        let btnH: CGFloat = 30
        let btnY: CGFloat = (bounds.height - btnH) / 2.0
        abortBtnRect = NSRect(x: bounds.width - abortW - 12, y: btnY, width: abortW, height: btnH)
        primaryBtnRect = NSRect(x: abortBtnRect.minX - primaryW - 8, y: btnY, width: primaryW, height: btnH)

        // Primary button: [接管] or [交回 Agent]
        let pPath = NSBezierPath(roundedRect: primaryBtnRect, xRadius: 9, yRadius: 9)
        if isPaused {
            NSColor(red: 0.14, green: 0.56, blue: 0.98, alpha: 0.95).setFill()
        } else {
            NSColor(white: 1.0, alpha: 0.13).setFill()
        }
        pPath.fill()
        let pTitle = isPaused ? "交回 Agent" : "接管"
        let pAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let pSize = (pTitle as NSString).size(withAttributes: pAttrs)
        (pTitle as NSString).draw(
            at: NSPoint(
                x: primaryBtnRect.minX + (primaryBtnRect.width - pSize.width) / 2.0,
                y: primaryBtnRect.minY + (primaryBtnRect.height - pSize.height) / 2.0
            ),
            withAttributes: pAttrs
        )

        // Abort button: [终止任务]
        let aPath = NSBezierPath(roundedRect: abortBtnRect, xRadius: 9, yRadius: 9)
        NSColor(red: 0.72, green: 0.22, blue: 0.24, alpha: 0.28).setFill()
        aPath.fill()
        let aAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12, weight: .medium),
            .foregroundColor: NSColor(red: 0.98, green: 0.52, blue: 0.52, alpha: 1.0),
        ]
        let aTitle = "终止任务"
        let aSize = (aTitle as NSString).size(withAttributes: aAttrs)
        (aTitle as NSString).draw(
            at: NSPoint(
                x: abortBtnRect.minX + (abortBtnRect.width - aSize.width) / 2.0,
                y: abortBtnRect.minY + (abortBtnRect.height - aSize.height) / 2.0
            ),
            withAttributes: aAttrs
        )
    }

    override func mouseDown(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        if primaryBtnRect.contains(pt) {
            onPrimaryAction?()
        } else if abortBtnRect.contains(pt) {
            onAbortAction?()
        }
    }
}

// MARK: - Overlay Coordinator

final class MacOverlayCoordinator: NSObject {
    let config: OverlayConfig
    let state = OverlayRuntimeState()
    var glowWindow: NSWindow!
    var glowView: GlowOverlayView!
    var pillWindow: ControlPillPanel!
    var pillView: ControlPillView!
    var udpFd: Int32 = -1
    var udpPort: UInt16 = 0
    var udpSource: DispatchSourceRead?
    var trackTimer: Timer?
    var missingTicks: Int = 0

    init(config: OverlayConfig) {
        self.config = config
        self.state.targetPids = config.targetPids
        super.init()
    }

    func start() {
        setupWindows()
        setupUdpServer()
        writeInfoFile()
        setupGlobalClickMonitor()
        trackTimer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    private func setupWindows() {
        glowWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 400, height: 300),
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        glowWindow.isOpaque = false
        glowWindow.backgroundColor = .clear
        glowWindow.hasShadow = false
        glowWindow.ignoresMouseEvents = true
        glowWindow.sharingType = config.excludeFromCapture ? .none : .readOnly
        glowWindow.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        glowView = GlowOverlayView(frame: glowWindow.contentView!.bounds)
        glowView.autoresizingMask = [.width, .height]
        glowView.state = state
        glowWindow.contentView = glowView

        pillWindow = ControlPillPanel(
            contentRect: NSRect(x: 0, y: 0, width: 356, height: 52),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        pillWindow.isOpaque = false
        pillWindow.backgroundColor = .clear
        pillWindow.hasShadow = true
        pillWindow.hidesOnDeactivate = false
        pillWindow.sharingType = config.excludeFromCapture ? .none : .readOnly
        pillWindow.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        pillView = ControlPillView(frame: pillWindow.contentView!.bounds)
        pillView.autoresizingMask = [.width, .height]
        pillView.state = state
        pillView.onPrimaryAction = { [weak self] in
            self?.handlePrimaryButton()
        }
        pillView.onAbortAction = { [weak self] in
            self?.handleAbortButton()
        }
        pillWindow.contentView = pillView
    }

    private func invokeControlBridge(action: String, reason: String = "") {
        DispatchQueue.global(qos: .userInitiated).async { [cfg = self.config] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: cfg.pythonExe)
            var args = [
                "-m", "oone_browser.cli",
                "--data-dir", cfg.dataDir,
                "--profile", cfg.profile,
                "--no-daemon",
                action,
            ]
            if !reason.isEmpty && (action == "pause" || action == "abort") {
                args.append(contentsOf: ["--reason", reason])
            }
            proc.arguments = args
            proc.standardOutput = Pipe()
            proc.standardError = Pipe()
            try? proc.run()
            proc.waitUntilExit()
        }
    }

    private func handlePrimaryButton() {
        if state.controlStatus == "paused" {
            state.controlStatus = "running"
            state.actionLabel = "Agent 正在恢复"
            state.lastResumeMonotonic = ProcessInfo.processInfo.systemUptime
            invokeControlBridge(action: "resume")
        } else {
            state.controlStatus = "paused"
            state.actionLabel = "已由您接管（暂停中）"
            invokeControlBridge(action: "pause", reason: "user_takeover_button")
        }
        glowView.needsDisplay = true
        pillView.needsDisplay = true
    }

    private func handleAbortButton() {
        state.controlStatus = "aborted"
        invokeControlBridge(action: "abort", reason: "user_aborted_button")
        shutdown()
    }

    private func setupGlobalClickMonitor() {
        guard config.autoTakeoverOnClick else { return }
        // Works silently when Accessibility/Input Monitoring is granted; returns nil or receives no events otherwise.
        let monitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
            guard let self = self else { return }
            guard self.state.controlStatus == "running", self.state.targetVisible else { return }
            let now = ProcessInfo.processInfo.systemUptime
            if now - self.state.lastResumeMonotonic < 0.4 { return }
            let mouseLoc = NSEvent.mouseLocation
            // Skip clicks on our own control pill
            if self.pillWindow.frame.contains(mouseLoc) { return }
            let targetAppKitRect = cgRectToAppKit(self.state.targetFrameTopLeft)
            if !targetAppKitRect.contains(mouseLoc) { return }
            // Only auto-pause when the target Chrome process is currently frontmost
            if let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
               self.state.targetPids.contains(frontPid) {
                self.state.controlStatus = "paused"
                self.state.actionLabel = "已由您接管（暂停中）"
                self.invokeControlBridge(action: "pause", reason: "user_clicked_browser")
                self.glowView.needsDisplay = true
                self.pillView.needsDisplay = true
            }
        }
        state.globalClickMonitorActive = (monitor != nil)
        // Optional foreground-only double-Esc emergency stop (0.8s window; silently no-ops without permission).
        _ = NSEvent.addGlobalMonitorForEvents(matching: [.keyDown]) { [weak self] event in
            guard let self = self else { return }
            guard event.keyCode == 53, !event.isARepeat else { return }
            guard self.state.controlStatus == "running", self.state.targetVisible else {
                self.state.lastEscPressMonotonic = 0
                return
            }
            guard let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
                  self.state.targetPids.contains(frontPid) else {
                self.state.lastEscPressMonotonic = 0
                return
            }
            let now = ProcessInfo.processInfo.systemUptime
            if now - self.state.lastResumeMonotonic < 0.4 { return }
            if self.state.lastEscPressMonotonic > 0 && (now - self.state.lastEscPressMonotonic) <= 0.8 {
                self.state.lastEscPressMonotonic = 0
                self.state.controlStatus = "paused"
                self.state.actionLabel = "已由您接管（双击 Esc 暂停）"
                self.invokeControlBridge(action: "pause", reason: "user_double_esc")
                self.glowView.needsDisplay = true
                self.pillView.needsDisplay = true
            } else {
                self.state.lastEscPressMonotonic = now
            }
        }
    }

    private func setupUdpServer() {
        udpFd = socket(AF_INET, SOCK_DGRAM, 0)
        guard udpFd >= 0 else { return }
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(0)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")

        let bindRes = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(udpFd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bindRes == 0 else { close(udpFd); udpFd = -1; return }

        var boundAddr = sockaddr_in()
        var addrLen = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &boundAddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(udpFd, $0, &addrLen)
            }
        }
        udpPort = UInt16(bigEndian: boundAddr.sin_port)

        let src = DispatchSource.makeReadSource(fileDescriptor: udpFd, queue: .main)
        src.setEventHandler { [weak self] in
            self?.drainUdpPacket()
        }
        src.resume()
        udpSource = src
    }

    private func drainUdpPacket() {
        var buf = [UInt8](repeating: 0, count: 8192)
        var senderAddr = sockaddr_in()
        var senderLen = socklen_t(MemoryLayout<sockaddr_in>.size)
        let n = withUnsafeMutablePointer(to: &senderAddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                recvfrom(udpFd, &buf, buf.count, 0, $0, &senderLen)
            }
        }
        guard n > 0 else { return }
        let data = Data(bytes: buf, count: n)
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let tok = obj["token"] as? String, tok == config.token,
              let kind = obj["type"] as? String else {
            return
        }

        switch kind {
        case "ping":
            let reply: [String: Any] = [
                "ok": true,
                "state": [
                    "backend": "macos_appkit",
                    "control_status": state.controlStatus,
                    "target_visible": state.targetVisible,
                    "click_to_takeover": state.globalClickMonitorActive,
                    "capture_excluded": config.excludeFromCapture,
                    "double_esc_takeover": state.globalClickMonitorActive,
                ],
            ]
            if let out = try? JSONSerialization.data(withJSONObject: reply) {
                out.withUnsafeBytes { raw in
                    withUnsafePointer(to: &senderAddr) {
                        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { sptr in
                            _ = sendto(udpFd, raw.baseAddress, out.count, 0, sptr, senderLen)
                        }
                    }
                }
            }
        case "stop":
            shutdown()
        case "cursor":
            if let x = obj["x"] as? Double, let y = obj["y"] as? Double {
                state.cursorCssX = CGFloat(x)
                state.cursorCssY = CGFloat(y)
                state.cursorVisible = true
            }
            if let lbl = obj["label"] as? String, !lbl.isEmpty {
                state.actionLabel = lbl
            }
            glowView.needsDisplay = true
        case "action":
            if let lbl = obj["label"] as? String, !lbl.isEmpty {
                state.actionLabel = lbl
            }
            glowView.needsDisplay = true
        case "viewport":
            if let vw = obj["width"] as? Double, vw > 0 { state.viewportW = CGFloat(vw) }
            if let vh = obj["height"] as? Double, vh > 0 { state.viewportH = CGFloat(vh) }
            glowView.needsDisplay = true
        case "control":
            if let st = obj["status"] as? String {
                state.controlStatus = st
                if st == "paused" {
                    state.actionLabel = "已由您接管（暂停中）"
                } else if st == "running" {
                    state.actionLabel = "Agent 正在控制"
                    state.lastResumeMonotonic = ProcessInfo.processInfo.systemUptime
                }
            }
            glowView.needsDisplay = true
            pillView.needsDisplay = true
        case "target":
            if let pids = obj["pids"] as? [Int] {
                state.targetPids = Set(pids.map { Int32($0) })
            }
        default:
            break
        }
    }

    private func writeInfoFile() {
        guard !config.infoPath.isEmpty else { return }
        let payload: [String: Any] = [
            "profile": config.profile,
            "pid": Int(ProcessInfo.processInfo.processIdentifier),
            "backend": "macos_appkit",
            "udp_port": Int(udpPort),
            "cdp_port": config.cdpPort,
            "token": config.token,
            "click_to_takeover": config.autoTakeoverOnClick,
            "capture_excluded": config.excludeFromCapture,
            "double_esc_takeover": true,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload) {
            let url = URL(fileURLWithPath: config.infoPath)
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? data.write(to: url, options: .atomic)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: config.infoPath)
        }
    }

    private func tick() {
        state.pulsePhase += 0.14
        if let found = findChromeWindow(pids: state.targetPids) {
            missingTicks = 0
            state.targetVisible = true
            state.targetWindowNumber = found.windowNumber
            state.targetFrameTopLeft = found.bounds

            let appKitFrame = cgRectToAppKit(found.bounds)
            if glowWindow.frame != appKitFrame {
                glowWindow.setFrame(appKitFrame, display: false)
            }
            glowWindow.order(.above, relativeTo: found.windowNumber)

            let pillW: CGFloat = 356
            let pillH: CGFloat = 52
            let pillX = appKitFrame.origin.x + (appKitFrame.width - pillW) / 2.0
            let pillY = appKitFrame.origin.y + 18.0
            let pillFrame = NSRect(x: pillX, y: pillY, width: pillW, height: pillH)
            if pillWindow.frame != pillFrame {
                pillWindow.setFrame(pillFrame, display: false)
            }
            pillWindow.order(.above, relativeTo: glowWindow.windowNumber)
            glowView.needsDisplay = true
        } else {
            state.targetVisible = false
            glowWindow.orderOut(nil)
            pillWindow.orderOut(nil)
            // Check whether any tracked browser PID is still alive
            let anyAlive = state.targetPids.contains { kill($0, 0) == 0 }
            if !anyAlive {
                missingTicks += 1
                if missingTicks > 40 {
                    shutdown()
                }
            }
        }
    }

    private func shutdown() {
        trackTimer?.invalidate()
        udpSource?.cancel()
        if udpFd >= 0 { close(udpFd); udpFd = -1 }
        if !config.infoPath.isEmpty {
            try? FileManager.default.removeItem(atPath: config.infoPath)
        }
        NSApplication.shared.terminate(nil)
    }
}

// MARK: - Main Entry

let cfg = parseArgs()
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let coordinator = MacOverlayCoordinator(config: cfg)
coordinator.start()
app.run()
