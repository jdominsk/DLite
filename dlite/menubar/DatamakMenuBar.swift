import AppKit
import ServiceManagement
import SwiftUI

@main
enum DatamakMenuBar {
    @MainActor
    static func main() {
        let app = NSApplication.shared
        let delegate = MenuBarDelegate()
        app.delegate = delegate
        app.setActivationPolicy(delegate.opensWindow ? .regular : .accessory)
        withExtendedLifetime(delegate) { app.run() }
    }
}

private struct SnapshotReader {
    let python: String
    let script: URL?
    let liteRoot: String
    let configDirectory: String?
    let isDemo: Bool

    enum ReadError: LocalizedError {
        case missingScript
        case processFailed(String)

        var errorDescription: String? {
            switch self {
            case .missingScript:
                return "The menu bar app is missing its DLite snapshot reader."
            case .processFailed(let detail):
                return detail.isEmpty ? "The DLite snapshot reader stopped." : detail
            }
        }
    }

    init(bundle: Bundle) {
        let environment = ProcessInfo.processInfo.environment
        func setting(_ variable: String, _ legacyVariable: String, _ key: String, _ legacyKey: String) -> String? {
            let candidates = [
                environment[variable], environment[legacyVariable],
                bundle.object(forInfoDictionaryKey: key) as? String,
                bundle.object(forInfoDictionaryKey: legacyKey) as? String
            ]
            return candidates.compactMap { $0 }.first { !$0.isEmpty }
        }
        python = setting("DLITE_PYTHON", "DATAMAK_PYTHON", "DLitePython", "DatamakPython") ?? "/usr/bin/python3"
        script = bundle.url(forResource: "snapshot", withExtension: "py")
        liteRoot = setting("DLITE_ROOT", "DATAMAK_LITE_ROOT", "DLiteRoot", "DatamakLiteRoot") ?? ""
        configDirectory = setting("DLITE_HOME", "DATAMAK_HOME", "DLiteHome", "DatamakHome")
        isDemo = bundle.object(forInfoDictionaryKey: "DatamakDemo") as? Bool ?? false
    }

    func read() throws -> Snapshot {
        guard let script else { throw ReadError.missingScript }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        var arguments = ["-B", script.path]
        arguments.append(isDemo ? "--demo" : "--collect-usage")
        if let configDirectory, !configDirectory.isEmpty {
            arguments += ["--config-dir", configDirectory]
        }
        process.arguments = arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONPATH"] = liteRoot
        environment["DLITE_ROOT"] = liteRoot
        environment["DLITE_HOME"] = configDirectory
        process.environment = environment

        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        try process.run()

        let terminateOnTimeout = DispatchWorkItem {
            if process.isRunning { process.terminate() }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + 20, execute: terminateOnTimeout)
        defer { terminateOnTimeout.cancel() }

        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let diagnostic = String(decoding: data, as: UTF8.self)
                .split(whereSeparator: \.isNewline).last.map(String.init) ?? ""
            let message = process.terminationReason == .uncaughtSignal
                ? "The local DLite read timed out or was interrupted."
                : String(diagnostic.prefix(240))
            throw ReadError.processFailed(message)
        }

        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(Snapshot.self, from: data)
    }
}

@MainActor
private final class MenuBarState: ObservableObject {
    @Published var snapshot: Snapshot?
    @Published var error: String?
    @Published var isRefreshing = false
    @Published var lastChecked: Date?
    @Published var hasChanges = false
    @Published var newCompletions: Set<SimulationKey> = []
    @Published var archiveQueueReadError: String?
    @Published var presentation = 0
}

private struct MenuBarContent: View {
    @ObservedObject var state: MenuBarState
    let isDemo: Bool
    let onRefresh: () -> Void
    let onHide: () -> Void
    let onRestart: () -> Void
    let onAcknowledgeCompletion: (SimulationKey) -> Void
    let onAcknowledgeCompletions: () -> Void
    let archiveQueue: ArchiveQueue
    let remoteQuotas: RemoteQuotaStore
    let statusSync: StatusSyncStore
    let resizePanel: ((CGFloat) -> Void)?

    var body: some View {
        Dashboard(snapshot: state.snapshot, error: state.error, isRefreshing: state.isRefreshing,
                  isDemo: isDemo, lastChecked: state.lastChecked, hasChanges: state.hasChanges,
                  newCompletions: state.newCompletions, onAcknowledgeCompletion: onAcknowledgeCompletion,
                  onAcknowledgeCompletions: onAcknowledgeCompletions,
                  onRefresh: onRefresh, onHide: onHide, onRestart: onRestart, archiveQueue: archiveQueue,
                  archiveQueueReadError: state.archiveQueueReadError, remoteQuotas: remoteQuotas,
                  statusSync: statusSync, presentation: state.presentation, resizePanel: resizePanel)
    }
}

@MainActor
private final class MenuBarDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    private let state = MenuBarState()
    private let reader = SnapshotReader(bundle: .main)
    private lazy var archiveQueue = ArchiveQueue(isDemo: reader.isDemo)
    private lazy var remoteQuotas = RemoteQuotaStore(
        bundle: .main, python: reader.python, enabled: !reader.isDemo, liteRoot: reader.liteRoot,
        configDirectory: reader.configDirectory, jobTracking: statusSync.jobTracking
    )
    private lazy var statusSync = StatusSyncStore(
        bundle: .main, python: reader.python, liteRoot: reader.liteRoot, configDirectory: reader.configDirectory
    ) { [weak self] in self?.refreshAfterStatusSync() }
    private lazy var appUpdate = AppUpdate(
        bundle: .main, python: reader.python, liteRoot: reader.liteRoot,
        configDirectory: reader.configDirectory, opensWindow: opensWindow
    )
    private var updateMenuItem: NSMenuItem?
    private var updateInProgress = false
    private var installer: Process?
    private var restartProcess: Process?
    private let popover = NSPopover()
    private var statusItem: NSStatusItem?
    private var dashboardWindow: NSWindow?
    private var pollTimer: Timer?
    private var simulationCheckTimer: Timer?
    private var pendingQuotaRefresh = false
    private var pendingStatusSyncRefresh = false
    private var seenSnapshot: Snapshot?
    private var changedProjectNames: [String] = []

    var opensWindow: Bool {
        reader.isDemo || Bundle.main.object(forInfoDictionaryKey: "DatamakDashboardWindow") as? Bool == true
    }

    private var canManageOpenAtLogin: Bool {
        let installedApp = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Applications/Datamak Lite User.app", isDirectory: true)
        return Bundle.main.bundleIdentifier == "org.datamak.lite.menubar.user"
            && Bundle.main.bundleURL.resolvingSymlinksInPath().path == installedApp.resolvingSymlinksInPath().path
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let content = MenuBarContent(state: state, isDemo: reader.isDemo, onRefresh: { [weak self] in
            self?.refreshFromDashboard()
        }, onHide: { [weak self] in
            self?.hideDashboard()
        }, onRestart: { [weak self] in
            self?.restartApp()
        }, onAcknowledgeCompletion: { [weak self] key in
            self?.acknowledgeCompletion(key)
        }, onAcknowledgeCompletions: { [weak self] in
            self?.acknowledgeCompletions()
        }, archiveQueue: archiveQueue, remoteQuotas: remoteQuotas, statusSync: statusSync,
           resizePanel: opensWindow ? nil : { [weak self] delta in self?.resizePopover(by: delta) })
        let controller = NSHostingController(rootView: content)
        if opensWindow {
            if let iconURL = Bundle.main.url(forResource: "Datamak", withExtension: "icns"),
               let icon = NSImage(contentsOf: iconURL) {
                NSApp.applicationIconImage = icon
            }
            controller.sizingOptions = [.minSize, .maxSize]
            let window = NSWindow(contentViewController: controller)
            let title = Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "DLite"
            window.title = title
            window.styleMask = [.titled, .closable, .miniaturizable, .resizable]
            window.setContentSize(Dashboard.defaultSize)
            window.isReleasedWhenClosed = false
            window.center()
            dashboardWindow = window
            installApplicationMenu(title: title)
            showDashboardWindow()
        } else {
            controller.sizingOptions = []
            let item = NSStatusBar.system.statusItem(withLength: 31)
            if let button = item.button {
                button.target = self
                button.action = #selector(statusItemPressed(_:))
                button.sendAction(on: [.leftMouseUp, .rightMouseUp])
                button.imagePosition = .imageOnly
            }
            statusItem = item
            popover.contentViewController = controller
            popover.contentSize = Dashboard.defaultSize
            popover.behavior = .transient
            popover.delegate = self
        }

        refresh()
        pollTimer = Timer.scheduledTimer(timeInterval: 60, target: self, selector: #selector(refresh),
                                         userInfo: nil, repeats: true)
        if !reader.isDemo {
            simulationCheckTimer = Timer.scheduledTimer(timeInterval: 3600, target: self,
                                                        selector: #selector(checkActiveSimulations),
                                                        userInfo: nil, repeats: true)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        simulationCheckTimer?.invalidate()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if opensWindow { showDashboardWindow() }
        return false
    }

    private func showDashboardWindow() {
        state.presentation += 1
        dashboardWindow?.deminiaturize(nil)
        dashboardWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate()
    }

    private func hideDashboard() {
        if opensWindow {
            dashboardWindow?.orderOut(nil)
        } else {
            popover.performClose(nil)
        }
    }

    private func restartApp() {
        guard restartProcess == nil, installer == nil else { return }
        guard let executable = Bundle.main.executableURL,
              FileManager.default.isExecutableFile(atPath: executable.path) else {
            showAppMessage("The app bundle could not be found. Build DLite again and reopen it.",
                           title: "Couldn’t restart DLite")
            return
        }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        // LaunchServices can reactivate this process if it receives the request before we exit.
        process.arguments = ["-c", """
            remaining=150
            while kill -0 "$1" 2>/dev/null; do
                if [ "$remaining" -eq 0 ]; then exit 1; fi
                remaining=$((remaining - 1))
                /bin/sleep 0.1
            done
            exec /usr/bin/open -a "$2"
            """, "datamak-restart", String(ProcessInfo.processInfo.processIdentifier), Bundle.main.bundleURL.path]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
            restartProcess = process
            NSApp.terminate(nil)
        } catch {
            showAppMessage(error.localizedDescription, title: "Couldn’t restart DLite")
        }
    }

    private func resizePopover(by delta: CGFloat) {
        let visibleHeight = (statusItem?.button?.window?.screen ?? NSScreen.main)?.visibleFrame.height
        let maximum = visibleHeight.map { max(1, $0 - 16) } ?? Dashboard.defaultSize.height
        let minimum = min(420, maximum)
        let height = min(maximum, max(minimum, popover.contentSize.height + delta))
        guard height != popover.contentSize.height else { return }
        let animates = popover.animates
        popover.animates = false
        popover.contentSize = NSSize(width: Dashboard.defaultSize.width, height: height)
        popover.animates = animates
    }

    private func installApplicationMenu(title: String) {
        let menuBar = NSMenu()
        let application = NSMenuItem()
        let submenu = NSMenu()
        submenu.autoenablesItems = false
        if appUpdate != nil {
            updateMenuItem = addUpdateItem(to: submenu)
            submenu.addItem(.separator())
        }
        let quit = submenu.addItem(withTitle: "Quit \(title)", action: #selector(NSApplication.terminate(_:)),
                                   keyEquivalent: "q")
        quit.target = NSApp
        application.submenu = submenu
        menuBar.addItem(application)
        NSApp.mainMenu = menuBar
    }

    @objc private func statusItemPressed(_ button: NSStatusBarButton) {
        let below: NSRectEdge = button.isFlipped ? .maxY : .minY
        let event = NSApp.currentEvent
        if event?.type == .rightMouseUp || event?.modifierFlags.contains(.control) == true {
            if popover.isShown { hideDashboard() }
            let menu = NSMenu()
            menu.autoenablesItems = false
            if canManageOpenAtLogin {
                addOpenAtLoginItems(to: menu)
                menu.addItem(.separator())
            }
            if appUpdate != nil {
                addUpdateItem(to: menu)
                menu.addItem(.separator())
            }
            let quit = menu.addItem(withTitle: "Quit DLite", action: #selector(NSApplication.terminate(_:)),
                                    keyEquivalent: "")
            quit.target = NSApp
            menu.popUp(positioning: nil, at: .init(x: button.bounds.minX,
                                                  y: button.isFlipped ? button.bounds.maxY : button.bounds.minY),
                       in: button)
            return
        }
        if popover.isShown {
            hideDashboard()
        } else {
            state.presentation += 1
            resizePopover(by: 0)
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: below)
            refresh()
        }
    }

    func popoverDidClose(_ notification: Notification) {
        seenSnapshot = state.snapshot
        state.hasChanges = false
        changedProjectNames = []
        updateStatusItem()
    }

    private func refreshFromDashboard() {
        pendingQuotaRefresh = true
        refresh()
    }

    @objc private func checkActiveSimulations() {
        guard let snapshot = state.snapshot else { return }
        statusSync.refreshAll(snapshot.statusSyncTargets(activeOnly: true), automatic: true)
    }

    private func acknowledgeCompletion(_ key: SimulationKey) {
        if state.newCompletions.remove(key) != nil {
            updateStatusItem()
        }
    }

    private func acknowledgeCompletions() {
        state.newCompletions.removeAll()
        updateStatusItem()
    }

    @objc private func refresh() {
        checkForUpdates(manual: false)
        guard !state.isRefreshing else { return }
        do {
            try archiveQueue.reload()
            state.archiveQueueReadError = nil
        } catch {
            state.archiveQueueReadError = error.localizedDescription
        }
        state.isRefreshing = true
        updateStatusItem()

        DispatchQueue.global(qos: .utility).async { [reader, weak self] in
            let result = Result { try reader.read() }
            DispatchQueue.main.async { [weak self] in self?.finishRefresh(result) }
        }
    }

    private func refreshAfterStatusSync() {
        if state.isRefreshing {
            pendingStatusSyncRefresh = true
        } else {
            refresh()
        }
    }

    private func addOpenAtLoginItems(to menu: NSMenu) {
        let item = menu.addItem(withTitle: "Open at Login", action: #selector(toggleOpenAtLogin),
                                keyEquivalent: "")
        item.target = self
        switch SMAppService.mainApp.status {
        case .enabled: item.state = .on
        case .requiresApproval:
            item.title = "Open at Login (Approval Required)"
            item.state = .mixed
        case .notRegistered: item.state = .off
        case .notFound: item.title = "Open at Login (Unavailable)"
        @unknown default: item.title = "Open at Login (Unavailable)"
        }
        let settings = menu.addItem(withTitle: "Login Items Settings…", action: #selector(openLoginItemsSettings),
                                    keyEquivalent: "")
        settings.target = self
    }

    @objc private func openLoginItemsSettings() {
        SMAppService.openSystemSettingsLoginItems()
    }

    @objc private func toggleOpenAtLogin() {
        switch SMAppService.mainApp.status {
        case .enabled:
            setOpenAtLogin(false)
        case .notRegistered:
            let alert = NSAlert()
            alert.messageText = "Open DLite at Login?"
            alert.informativeText = "DLite will open when you sign in to this Mac. If you previously added DLite to Open at Login, remove the old entry in Login Items Settings before enabling here."
            alert.addButton(withTitle: "Enable")
            alert.addButton(withTitle: "Login Items Settings…")
            alert.addButton(withTitle: "Cancel").keyEquivalent = "\u{1b}"
            presentAppAlert(alert) { [weak self] response in
                if response == .alertFirstButtonReturn { self?.setOpenAtLogin(true) }
                if response == .alertSecondButtonReturn { self?.openLoginItemsSettings() }
            }
        case .requiresApproval:
            showLoginApproval()
        case .notFound:
            showAppMessage("macOS could not find the DLite login item. Reinstall DLite User and try again.",
                           title: "Open at Login unavailable")
        @unknown default:
            showAppMessage("Check the DLite entry in Login Items Settings.", title: "Open at Login unavailable")
        }
    }

    private func setOpenAtLogin(_ enabled: Bool) {
        let service = SMAppService.mainApp
        let expected: SMAppService.Status = enabled ? .enabled : .notRegistered
        let changeError: Error?
        do {
            if enabled { try service.register() } else { try service.unregister() }
            changeError = nil
        } catch {
            changeError = error
        }
        let status = service.status
        guard status != expected else { return }
        if enabled && status == .requiresApproval {
            showLoginApproval()
        } else if let changeError {
            showAppMessage(changeError.localizedDescription, title: "Couldn’t change Open at Login")
        } else {
            showAppMessage("macOS did not confirm the requested change. Check the DLite entry in Login Items Settings.",
                           title: "Open at Login status")
        }
    }

    private func showLoginApproval() {
        let alert = NSAlert()
        alert.messageText = "Open at Login needs approval"
        alert.informativeText = "Approve DLite in Login Items Settings to start it when you sign in. You can also remove the DLite login registration."
        alert.addButton(withTitle: "Login Items Settings…")
        alert.addButton(withTitle: "Remove Registration")
        alert.addButton(withTitle: "Cancel").keyEquivalent = "\u{1b}"
        presentAppAlert(alert) { [weak self] response in
            if response == .alertFirstButtonReturn { self?.openLoginItemsSettings() }
            if response == .alertSecondButtonReturn { self?.setOpenAtLogin(false) }
        }
    }

    @discardableResult
    private func addUpdateItem(to menu: NSMenu) -> NSMenuItem {
        let item = menu.addItem(withTitle: "", action: #selector(updateApp(_:)), keyEquivalent: "")
        item.target = self
        configureUpdateItem(item)
        return item
    }

    private func configureUpdateItem(_ item: NSMenuItem) {
        item.isEnabled = !updateInProgress
        if updateInProgress {
            item.title = "Checking for Updates…"
        } else if appUpdate?.pendingApp != nil {
            item.title = "Relaunch to Update"
        } else {
            item.title = "Check for Updates…"
        }
    }

    @objc private func updateApp(_ sender: NSMenuItem) {
        guard let appUpdate, !updateInProgress else { return }
        if let path = appUpdate.pendingApp {
            prepareRelaunch(appUpdate: appUpdate, stagedApp: path)
        } else {
            checkForUpdates(manual: true)
        }
    }

    private func checkForUpdates(manual: Bool) {
        guard let appUpdate, !updateInProgress, appUpdate.beginCheck(manual: manual) else { return }
        setUpdateInProgress(true)
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let result = Result { try appUpdate.check() }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if case let .success(update) = result, update.state == "staged", let path = update.stagedApp {
                    appUpdate.rememberPendingApp(path)
                    self.setUpdateInProgress(false)
                    if let revision = update.revision, appUpdate.beginPrompt(for: revision) {
                        self.promptForUpdate(appUpdate, stagedApp: path)
                    } else if manual {
                        self.showAppMessage(update.message)
                    }
                    return
                }
                self.setUpdateInProgress(false)
                if manual {
                    switch result {
                    case .success(let update): self.showAppMessage(update.message)
                    case .failure(let error): self.showAppMessage(error.localizedDescription)
                    }
                }
            }
        }
    }

    private func promptForUpdate(_ appUpdate: AppUpdate, stagedApp: String) {
        let alert = NSAlert()
        alert.messageText = "DLite update available"
        alert.informativeText = "A newer version from GitHub is ready to install."
        alert.addButton(withTitle: "Relaunch to Update")
        alert.addButton(withTitle: "Later").keyEquivalent = "\u{1b}"
        presentAppAlert(alert) { [weak self] response in
            guard let self, response == .alertFirstButtonReturn, !self.updateInProgress else { return }
            self.prepareRelaunch(appUpdate: appUpdate, stagedApp: stagedApp)
        }
    }

    private func prepareRelaunch(appUpdate: AppUpdate, stagedApp: String) {
        setUpdateInProgress(true)
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let result = Result { try appUpdate.startInstall(stagedApp) }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                switch result {
                case .success(let installer):
                    self.installer = installer
                    NSApp.terminate(nil)
                case .failure(let error):
                    self.setUpdateInProgress(false)
                    self.showAppMessage(error.localizedDescription)
                }
            }
        }
    }

    private func setUpdateInProgress(_ inProgress: Bool) {
        updateInProgress = inProgress
        if let updateMenuItem { configureUpdateItem(updateMenuItem) }
        updateStatusItem()
    }

    private func showAppMessage(_ message: String, title: String = "DLite Updates") {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        presentAppAlert(alert) { _ in }
    }

    private func presentAppAlert(_ alert: NSAlert, completion: @escaping (NSApplication.ModalResponse) -> Void) {
        if let dashboardWindow, dashboardWindow.isVisible, dashboardWindow.attachedSheet == nil {
            alert.beginSheetModal(for: dashboardWindow, completionHandler: completion)
        } else {
            NSApp.activate()
            completion(alert.runModal())
        }
    }

    private func finishRefresh(_ result: Result<Snapshot, Error>) {
        state.isRefreshing = false
        switch result {
        case .success(let snapshot):
            if let previousSnapshot = state.snapshot, !reader.isDemo {
                state.newCompletions.formUnion(snapshot.newlyFinishedSimulationKeys(since: previousSnapshot))
                state.newCompletions.formIntersection(snapshot.finishedSimulationKeys)
            }
            let previous = seenSnapshot ?? snapshot
            seenSnapshot = previous
            let before = projectContent(previous)
            let after = projectContent(snapshot)
            changedProjectNames = after.filter { !before.contains($0) }.map(\.name)
            changedProjectNames += before.filter { old in !after.contains { $0.uid == old.uid } }.map(\.name)
            state.hasChanges = !changedProjectNames.isEmpty
                || machineContent(previous) != machineContent(snapshot)
                || previous.alerts != snapshot.alerts
                || previous.hpcStatus != snapshot.hpcStatus
            state.snapshot = snapshot
            state.lastChecked = Date()
            state.error = nil
        case .failure(let error):
            state.error = error.localizedDescription
        }
        if pendingQuotaRefresh {
            pendingQuotaRefresh = false
            for machine in state.snapshot?.machines ?? [] {
                remoteQuotas.refresh(machineID: machine.id)
            }
        }
        updateStatusItem()
        if pendingStatusSyncRefresh {
            pendingStatusSyncRefresh = false
            refresh()
        }
    }

    private func projectContent(_ snapshot: Snapshot) -> [ProjectSnapshot] {
        snapshot.projects.map { project in
            var project = project
            project.databaseBytes = nil
            project.databaseShared = nil
            project.updatedAt = nil
            project.checkedAt = nil
            return project
        }
    }

    private func machineContent(_ snapshot: Snapshot) -> [MachineSnapshot] {
        snapshot.machines.map { machine in
            var machine = machine
            machine.updatedAt = nil
            return machine
        }
    }

    private func updateStatusItem() {
        guard let button = statusItem?.button else { return }
        let requiresAttention = state.error != nil || state.snapshot?.hasAttention == true
        let updateReady = appUpdate?.pendingApp != nil
        let newlyFinished = state.newCompletions.count
        button.image = statusImage(requiresAttention: requiresAttention, hasChanges: state.hasChanges || updateReady,
                                   newlyFinished: newlyFinished > 0)

        var tooltip = [appUpdate == nil ? "DLite · Developer" : "DLite · User"]
        if state.error != nil {
            tooltip.append("Local refresh failed. Open DLite for details.")
        } else if let snapshot = state.snapshot {
            let simulations = snapshot.simulationFeed
            let running = simulations.filter { $0.run.state == "running" }.count
            let pending = simulations.filter { $0.run.state == "pending" }.count
            tooltip.append("Simulations · \(running) running · \(pending) pending")
            if snapshot.hasAttention {
                tooltip.append(snapshot.alerts.first?.title ?? "Some projects need review.")
            }
        } else {
            tooltip.append("Reading local project data…")
        }
        if newlyFinished > 0 { tooltip.append("\(newlyFinished) newly finished") }
        if state.hasChanges {
            let names = changedProjectNames.prefix(2).joined(separator: ", ")
            tooltip.append(names.isEmpty ? "DLite records changed" : "Updated: \(names)")
        }
        if updateReady {
            tooltip.append("App update ready. Right-click to relaunch.")
        }
        button.toolTip = tooltip.joined(separator: "\n")
        button.setAccessibilityLabel(tooltip.joined(separator: ". "))
    }
}

let datamakProjectMark = NSImage(size: NSSize(width: 26, height: 18), flipped: false) { _ in
    NSColor.black.set()
    // The torus and three pixels come from the Datamak mark.
    let torus = NSBezierPath()
    torus.move(to: NSPoint(x: 4, y: 3.4))
    torus.curve(to: NSPoint(x: 17, y: 15), controlPoint1: NSPoint(x: 0, y: 8.2),
                controlPoint2: NSPoint(x: 8, y: 14.9))
    torus.move(to: NSPoint(x: 4, y: 3.4))
    torus.curve(to: NSPoint(x: 17, y: 6.7), controlPoint1: NSPoint(x: 7.6, y: 2.4),
                controlPoint2: NSPoint(x: 9, y: 6.5))
    torus.move(to: NSPoint(x: 9.2, y: 8.2))
    torus.curve(to: NSPoint(x: 17, y: 11.3), controlPoint1: NSPoint(x: 11, y: 10.3),
                controlPoint2: NSPoint(x: 13, y: 11.1))
    torus.appendOval(in: NSRect(x: 2.6, y: 3.6, width: 7.5, height: 7.5))
    torus.lineWidth = 1.8
    torus.lineCapStyle = .round
    torus.stroke()

    for dot in [NSPoint(x: 18.5, y: 14), NSPoint(x: 18.5, y: 10.4), NSPoint(x: 21.7, y: 12.2)] {
        NSBezierPath(rect: NSRect(origin: dot, size: NSSize(width: 2, height: 2))).fill()
    }
    return true
}

let dliteMark = Bundle.main.url(forResource: "DLiteMark", withExtension: "png")
    .flatMap { NSImage(contentsOf: $0) }

private let dliteMarkMask = dliteMark?.cgImage(forProposedRect: nil, context: nil, hints: nil)

private func statusImage(requiresAttention: Bool, hasChanges: Bool, newlyFinished: Bool) -> NSImage {
    let image = NSImage(size: NSSize(width: 26, height: 18), flipped: false) { _ in
        let color = newlyFinished ? NSColor.systemGreen : .black
        if let mask = dliteMarkMask, let context = NSGraphicsContext.current?.cgContext {
            let height: CGFloat = 16
            let width = height * CGFloat(mask.width) / CGFloat(mask.height)
            let frame = CGRect(x: 0.5, y: 1, width: width, height: height)
            context.saveGState()
            context.clip(to: frame, mask: mask)
            context.setFillColor(color.cgColor)
            context.fill(frame)
            context.restoreGState()
        }

        color.setStroke()
        color.setFill()
        if hasChanges {
            let ring = NSBezierPath(ovalIn: NSRect(x: 19.4, y: 1.8, width: 5.8, height: 5.8))
            ring.lineWidth = 1.4
            ring.stroke()
        }
        if requiresAttention {
            let diameter = hasChanges ? 2.7 : 4.6
            NSBezierPath(ovalIn: NSRect(x: 22.3 - diameter / 2, y: 4.7 - diameter / 2,
                                       width: diameter, height: diameter)).fill()
        }
        return true
    }
    image.isTemplate = !newlyFinished
    return image
}
