import Combine
import Foundation

struct StatusSyncChange: Decodable, Identifiable {
    let uid: String
    let name: String
    let previousStatus: String
    let status: String
    let evidence: String?

    var id: String { uid }
}

enum StatusSyncSource: String, CaseIterable, Decodable {
    case database
    case folders
    case polaris
    case aurora
    case selection

    var progressLabel: String {
        switch self {
        case .database: "Checking Perlmutter status"
        case .folders: "Checking registered Slurm jobs"
        case .polaris: "Checking Polaris status"
        case .aurora: "Checking Aurora status"
        case .selection: "Checking selected simulations"
        }
    }

    var machineName: String {
        switch self {
        case .database, .folders: "Perlmutter"
        case .polaris: "Polaris"
        case .aurora: "Aurora"
        case .selection: "Remote machine"
        }
    }

    var actionTitle: String {
        switch self {
        case .database: "Check Perlmutter status"
        case .folders: "Check Slurm jobs"
        case .polaris: "Check Polaris status"
        case .aurora: "Check Aurora status"
        case .selection: "Check project simulations"
        }
    }

    var resultTitle: String {
        switch self {
        case .database: "Remote pool databases"
        case .folders: "Registered Slurm jobs"
        case .polaris: "PBS on Polaris"
        case .aurora: "PBS on Aurora"
        case .selection: "Remote status"
        }
    }
}

struct StatusSyncSelection: Encodable {
    let databasePath: String
    let machine: String
    let runUids: [String]
    var preparedOnly: Bool?
}

private struct StatusSyncBatchRequest: Encodable {
    let projectUid: String
    let source: String
    let automatic: Bool
    let selection: StatusSyncSelection?
}

struct StatusSyncTarget: Identifiable {
    struct ID: Hashable {
        let projectUID: String
        let source: StatusSyncSource
        var databasePath: String?
        var machine: String?
    }

    let projectUID: String
    let projectName: String
    let source: StatusSyncSource
    var selection: StatusSyncSelection?

    var id: ID {
        ID(projectUID: projectUID, source: source, databasePath: selection?.databasePath, machine: selection?.machine)
    }

    var machineID: String { (selection?.machine ?? source.machineName).lowercased() }

    var title: String {
        guard let selection else { return projectName }
        if selection.preparedOnly == true { return "\(projectName) · \(selection.machine) · Prepared jobs" }
        return "\(projectName) · \(selection.machine) · \(selection.runUids.count.formatted()) selected"
    }

    static func selected(_ entries: [SimulationEntry], preparedProjects: [ProjectSnapshot] = [],
                         machines: Set<String>? = nil) -> [Self] {
        struct Group: Hashable {
            let projectUID: String
            let database: String
            let machine: String
        }
        let eligible = entries.filter { $0.project.databasePath != nil && $0.run.remoteMachine != nil }
        let groups = Dictionary(grouping: eligible) { entry in
            Group(projectUID: entry.project.uid, database: entry.id.database, machine: entry.machineID)
        }
        var targets = groups.map { key, members in
            let project = members[0].project
            let selection = StatusSyncSelection(databasePath: key.database, machine: key.machine,
                                                runUids: members.map { $0.id.uid })
            return Self(projectUID: key.projectUID, projectName: project.name, source: .selection, selection: selection)
        }
        // Each regular request already syncs all registrations for that project and site.
        // Preserve this scope even when status, code or date filters hide every run.
        for project in preparedProjects {
            guard let database = project.databaseKey ?? project.databasePath else { continue }
            for machine in project.preparedSites ?? [] where machines?.contains(machine) ?? true {
                let group = Group(projectUID: project.uid, database: database, machine: machine)
                guard groups[group] == nil else { continue }
                let selection = StatusSyncSelection(databasePath: database, machine: machine,
                                                    runUids: [], preparedOnly: true)
                targets.append(Self(projectUID: project.uid, projectName: project.name,
                                    source: .selection, selection: selection))
            }
        }
        return targets.sorted { ($0.projectUID, $0.selection?.machine ?? "") < ($1.projectUID, $1.selection?.machine ?? "") }
    }
}

struct StatusSyncBatch {
    let targets: [StatusSyncTarget]
    var automatic = false
    var results: [StatusSyncTarget.ID: StatusSyncResult] = [:]

    var completed: Int { results.count }
    var isRunning: Bool { completed < targets.count }
}

struct PoolActivity: Decodable, Identifiable {
    let uid: String
    let name: String
    let status: String
    let observedAt: String
    let attemptId: String?
    let completedStep: Int?
    var id: String { uid }
}

struct DoctorReport: Decodable, Sendable {
    let state: String
    let checks: [Check]

    struct Check: Decodable, Sendable {
        let key: String
        let state: String
        let message: String
        let action: String
    }
}

struct StatusSyncResult: Decodable {
    let state: String
    var message: String
    let source: StatusSyncSource?
    let sshHost: String?
    let connectArgs: [String]?
    let checked: Int?
    let skipped: Int?
    let unverified: Int?
    let changes: [StatusSyncChange]?
    let applied: Int?
    let recorded: Int?
    let reconciled: Int?
    let discovered: Int?
    let preparedChecked: Int?
    let preparedMissing: Int?
    let unreadablePools: Int?
    let reportedActive: [PoolActivity]?
    let tracking: JobTracking?

    init(error: Error, source: StatusSyncSource) {
        state = "unavailable"
        message = error.localizedDescription
        self.source = source
        sshHost = nil
        connectArgs = nil
        checked = nil
        skipped = nil
        unverified = nil
        changes = nil
        applied = nil
        recorded = nil
        reconciled = nil
        discovered = nil
        preparedChecked = nil
        preparedMissing = nil
        unreadablePools = nil
        reportedActive = nil
        tracking = nil
    }
}

@MainActor
final class StatusSyncStore: ObservableObject {
    let jobTracking: JobTrackingStore
    @Published private(set) var results: [String: [StatusSyncSource: StatusSyncResult]] = [:]
    @Published private(set) var runChecks: [String: (key: SimulationKey, result: StatusSyncResult?)] = [:]
    @Published private(set) var operations: [String: StatusSyncSource] = [:]
    @Published private(set) var batch: StatusSyncBatch?
    @Published private(set) var folderCatalog: FolderCatalog?
    @Published private(set) var folderActionInProgress = false
    @Published private(set) var isRefreshingJobs = false
    @Published private(set) var jobRefreshMessage: String?
    private var folderRevision = 0
    private var poolReports: [String: [String: PoolActivity]] = [:]

    func poolReport(project: String, uid: String) -> PoolActivity? {
        poolReports[project]?[uid]
    }
    @Published private(set) var isSavingReview = false
    @Published private(set) var reviewError: String?

    private struct ReviewRequest: Encodable {
        let runUid: String?
        let poolUid: String?
        let databasePath: String
        let version: String
        let decision: String
        let note: String
    }
    private let script: URL?
    private let doctorScript: URL?
    private let python: String
    private let liteRoot: String
    private let configDirectory: String?
    private let onRecorded: () -> Void

    init(bundle: Bundle, python: String, liteRoot: String, configDirectory: String?, onRecorded: @escaping () -> Void) {
        let script = bundle.url(forResource: "status_sync", withExtension: "py")
        self.script = script
        doctorScript = bundle.url(forResource: "doctor", withExtension: "py")
        self.python = python
        self.liteRoot = liteRoot
        self.configDirectory = configDirectory
        self.onRecorded = onRecorded
        let enabled = bundle.object(forInfoDictionaryKey: "DatamakDemo") as? Bool != true
        jobTracking = JobTrackingStore(enabled: enabled) { action, fields in
            try Self.run(JobTracking.self, action: action, source: .selection,
                         script: script, python: python, liteRoot: liteRoot, configDirectory: configDirectory,
                         request: try JSONEncoder().encode(fields), timeout: 120)
        }
        if enabled { refreshFolderBadge() }
    }

    func refreshJobs(_ machines: [String]) {
        guard !isRefreshingJobs, !machines.isEmpty else { return }
        struct Response: Decodable, Sendable { let message: String? }
        let (script, python, root, directory) = (self.script, self.python, liteRoot, configDirectory)
        isRefreshingJobs = true
        jobRefreshMessage = nil
        Task {
            defer { isRefreshingJobs = false }
            do {
                let response = try await Task.detached(priority: .utility) {
                    try Self.run(Response.self, action: "refresh-jobs", source: .selection,
                                 script: script, python: python, liteRoot: root, configDirectory: directory,
                                 request: try JSONEncoder().encode(machines), timeout: 75)
                }.value
                jobRefreshMessage = response.message
                onRecorded()
            } catch {
                jobRefreshMessage = error.localizedDescription
            }
        }
    }

    func refreshFolderBadge() {
        // The list comes from the local cache. Report failures when the user opens it.
        Task { try? await loadFolders() }
    }

    @discardableResult
    func loadFolders(_ action: String = "folder-list", _ payload: FolderRequest? = nil) async throws -> FolderCatalog {
        let revision = folderRevision
        let catalog = try await folderAction(FolderCatalog.self, action, payload)
        // A background list read must not reverse a review that finished while it was running.
        if action == "folder-list", revision != folderRevision, let folderCatalog { return folderCatalog }
        if action != "folder-list" { folderRevision += 1 }
        folderCatalog = catalog
        if action == "folder-discover" { onRecorded() }
        return catalog
    }

    func inspectFolders(_ ids: [String]) async throws -> [FolderPreview] {
        struct Inspection: Decodable { let previews: [FolderPreview] }
        return try await folderAction(Inspection.self, "folder-inspect", FolderRequest(ids: ids)).previews
    }

    func applyFolder(_ id: String, token: String, project: String) async throws -> String {
        struct Applied: Decodable { let message: String; let recorded: Int }
        let result = try await folderAction(Applied.self, "folder-apply",
                                            FolderRequest(id: id, token: token, projectUid: project))
        folderRevision += 1
        if result.recorded > 0 { onRecorded() }
        return result.message
    }

    private func folderAction<Response: Decodable & Sendable>(
        _ response: Response.Type, _ action: String, _ payload: FolderRequest?
    ) async throws -> Response {
        // The review panel can close and reopen while a site request is in progress.
        let exclusive = action != "folder-list"
        if exclusive {
            guard !folderActionInProgress else { throw SyncError.folderUnavailable("A folder check is already in progress.") }
            folderActionInProgress = true
        }
        defer { if exclusive { folderActionInProgress = false } }
        let (script, python, root, directory) = (self.script, self.python, liteRoot, configDirectory)
        return try await Task.detached(priority: .utility) {
            let encoder = JSONEncoder()
            encoder.keyEncodingStrategy = .convertToSnakeCase
            return try Self.run(response, action: action, source: .selection,
                                script: script, python: python, liteRoot: root, configDirectory: directory,
                                request: try payload.map(encoder.encode), timeout: 120)
        }.value
    }

    func refresh(projectUID: String, source: StatusSyncSource = .database) {
        guard source != .selection, batch?.isRunning != true, operations[projectUID] == nil else { return }
        startRefresh(projectUID: projectUID, source: source)
    }

    func refreshRun(projectUID: String, key: SimulationKey, machine: String, recoverFolders: Bool = false) {
        guard batch?.isRunning != true, operations[projectUID] == nil else { return }
        startRefresh(projectUID: projectUID, source: .selection, run: (key, machine), recoverFolders: recoverFolders)
    }

    func saveReview(projectUID: String, databasePath: String, runUID: String,
                    version: String, decision: String, note: String) {
        saveReview(projectUID: projectUID, request: ReviewRequest(
            runUid: runUID, poolUid: nil, databasePath: databasePath, version: version,
            decision: decision, note: note))
    }

    func dismissPool(projectUID: String, databasePath: String, poolUID: String,
                     version: String, decision: String, note: String) {
        saveReview(projectUID: projectUID, request: ReviewRequest(
            runUid: nil, poolUid: poolUID, databasePath: databasePath, version: version,
            decision: decision, note: note))
    }

    func setAgentUsage(enabled: Bool) {
        struct UsageRequest: Encodable { let enabled: Bool }
        saveLocalChange(projectUID: nil, action: "set-agent-usage", request: UsageRequest(enabled: enabled))
    }

    func setCodexUsage(enabled: Bool) async throws -> StatusSyncResult {
        let (script, python, root, directory) = (self.script, self.python, liteRoot, configDirectory)
        return try await Task.detached(priority: .userInitiated) {
            try Self.run(StatusSyncResult.self, action: "set-codex-usage", source: .database,
                         script: script, python: python, liteRoot: root, configDirectory: directory,
                         request: JSONEncoder().encode(["enabled": enabled]))
        }.value
    }

    func loadAgentUsage() async throws -> AgentUsageReport {
        let (script, python, root, directory) = (self.script, self.python, liteRoot, configDirectory)
        return try await Task.detached(priority: .userInitiated) {
            try Self.run(AgentUsageReport.self, action: "agent-usage", source: .database,
                         script: script, python: python, liteRoot: root, configDirectory: directory)
        }.value
    }

    func checkDLite(_ uid: String) async throws -> DoctorReport {
        let (script, python, root, directory) = (doctorScript, self.python, liteRoot, configDirectory)
        // Report prior sign-in requests only for this project. Never open an SSH connection here.
        let signIn = results[uid]?.values.contains { $0.state == "connect_required" } == true
            || runChecks[uid]?.result?.state == "connect_required"
            || batch?.results.contains { $0.key.projectUID == uid && $0.value.state == "connect_required" } == true
        let arguments = ["--project-uid", uid] + (signIn ? ["--sign-in-required"] : [])
        return try await Task.detached(priority: .userInitiated) {
            let data = try Self.helperOutput(script: script, python: python, liteRoot: root,
                                             configDirectory: directory, arguments: arguments, timeout: 20)
            return try JSONDecoder().decode(DoctorReport.self, from: data)
        }.value
    }

    private func saveReview(projectUID: String, request: ReviewRequest) {
        saveLocalChange(projectUID: projectUID, action: "review", request: request)
    }

    private func saveLocalChange<Request: Encodable & Sendable>(projectUID: String?, action: String, request: Request) {
        guard !isSavingReview else { return }
        isSavingReview = true
        reviewError = nil
        let script = self.script
        let python = self.python
        let liteRoot = self.liteRoot
        let configDirectory = self.configDirectory
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = Result {
                let encoder = JSONEncoder()
                encoder.keyEncodingStrategy = .convertToSnakeCase
                return try Self.run(StatusSyncResult.self, action: action, source: .database,
                                    projectUID: projectUID, script: script, python: python, liteRoot: liteRoot,
                                    configDirectory: configDirectory, request: encoder.encode(request), timeout: 10)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.isSavingReview = false
                switch outcome {
                case .success(let result) where result.state == "applied": self.onRecorded()
                case .success(let result): self.reviewError = result.message
                case .failure(let error): self.reviewError = error.localizedDescription
                }
            }
        }
    }

    func refreshAll(_ targets: [StatusSyncTarget], automatic: Bool = false) {
        guard !targets.isEmpty, batch?.isRunning != true, operations.isEmpty else { return }
        var seen = Set<StatusSyncTarget.ID>()
        let unique = targets.filter { seen.insert($0.id).inserted }
        // Keep each machine contiguous for the progress view, preserving first-seen order.
        let grouped = Dictionary(grouping: unique, by: \.machineID)
        var machines = Set<String>()
        let ordered = unique.filter { machines.insert($0.machineID).inserted }.flatMap { grouped[$0.machineID] ?? [] }
        batch = StatusSyncBatch(targets: ordered, automatic: automatic)
        refreshNextMachine()
    }

    private func refreshNextMachine() {
        guard let batch, batch.isRunning else { return }
        let target = batch.targets[batch.completed]
        let group = Array(batch.targets.dropFirst(batch.completed).prefix { $0.machineID == target.machineID })
        if group.count == 1 {
            startRefresh(projectUID: target.projectUID, source: target.source,
                         automatic: batch.automatic, selection: target.selection) { [weak self] result in
                guard let self else { return }
                self.batch?.results[target.id] = result
                self.refreshNextMachine()
            }
            return
        }

        // Python resolves the exact SSH account for each project before sharing any remote work.
        let requests = group.map { item in
            beginRefresh(projectUID: item.projectUID, source: item.source)
            return StatusSyncBatchRequest(projectUid: item.projectUID, source: item.source.rawValue,
                                          automatic: batch.automatic, selection: item.selection)
        }
        let (script, python, root, directory) = (self.script, self.python, liteRoot, configDirectory)
        Task {
            let responses: [StatusSyncResult]
            do {
                responses = try await Task.detached(priority: .utility) {
                    let encoder = JSONEncoder()
                    encoder.keyEncodingStrategy = .convertToSnakeCase
                    let items = try Self.run([StatusSyncResult].self, action: "refresh-batch", source: .selection,
                                             script: script, python: python, liteRoot: root, configDirectory: directory,
                                             request: encoder.encode(requests), timeout: 120)
                    guard items.count == requests.count else { throw SyncError.invalidResponse }
                    return items
                }.value
            } catch {
                responses = group.map { StatusSyncResult(error: error, source: $0.source) }
            }
            for (item, response) in zip(group, responses) {
                finishRefresh(response, projectUID: item.projectUID, source: item.source)
                self.batch?.results[item.id] = response
            }
            if responses.contains(where: { ($0.recorded ?? 0) > 0 }) { onRecorded() }
            refreshNextMachine()
            if operations.isEmpty && self.batch?.isRunning != true { refreshFolderBadge() }
        }
    }

    private func beginRefresh(projectUID: String, source: StatusSyncSource, run: SimulationKey? = nil) {
        operations[projectUID] = source
        runChecks[projectUID] = run.map { ($0, nil) }
        if source != .selection { results[projectUID]?[source] = nil }
    }

    private func finishRefresh(_ result: StatusSyncResult, projectUID: String, source: StatusSyncSource,
                               run: SimulationKey? = nil) {
        operations[projectUID] = nil
        jobTracking.receive(result.tracking)
        if let run {
            runChecks[projectUID] = (run, result)
        } else if source != .selection {
            results[projectUID, default: [:]][source] = result
        }
        // Only a project-wide database check supersedes all prior worker reports.
        if source == .database { poolReports[projectUID] = [:] }
        for report in result.reportedActive ?? [] {
            poolReports[projectUID, default: [:]][report.uid] = report
        }
    }

    private func startRefresh(
        projectUID: String, source: StatusSyncSource, automatic: Bool = false,
        run: (key: SimulationKey, machine: String)? = nil, selection: StatusSyncSelection? = nil,
        recoverFolders: Bool = false,
        completion: ((StatusSyncResult) -> Void)? = nil
    ) {
        beginRefresh(projectUID: projectUID, source: source, run: run?.key)
        let script = self.script
        let python = self.python
        let liteRoot = self.liteRoot
        let configDirectory = self.configDirectory
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = Result {
                let request: Data?
                let action: String
                if let run {
                    action = "refresh-run"
                    request = try JSONEncoder().encode(["run_uid": run.key.uid, "database_path": run.key.database,
                                                        "machine": run.machine])
                } else if let selection {
                    action = "refresh-selection"
                    let encoder = JSONEncoder()
                    encoder.keyEncodingStrategy = .convertToSnakeCase
                    request = try encoder.encode(selection)
                } else {
                    guard source != .selection else { throw SyncError.emptySelection }
                    action = automatic ? "poll" : "refresh"
                    request = nil
                }
                return try Self.run(StatusSyncResult.self, action: action, source: source, projectUID: projectUID,
                                    script: script, python: python, liteRoot: liteRoot,
                                    configDirectory: configDirectory, request: request, timeout: selection == nil ? 60 : 120,
                                    recoverFolders: recoverFolders)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                let result: StatusSyncResult
                switch outcome {
                case .success(let response):
                    result = response
                case .failure(let error):
                    result = StatusSyncResult(error: error, source: source)
                }
                self.finishRefresh(result, projectUID: projectUID, source: source, run: run?.key)
                if (result.recorded ?? 0) > 0 { self.onRecorded() }
                completion?(result)
                if self.operations.isEmpty && self.batch?.isRunning != true { self.refreshFolderBadge() }
            }
        }
    }

    func updateConnectionMessage(projectUID: String, source: StatusSyncSource, run: SimulationKey? = nil,
                                 selectionID: StatusSyncTarget.ID? = nil, message: String) {
        if let run {
            if runChecks[projectUID]?.key == run {
                runChecks[projectUID]?.result?.message = message
            }
            return
        }
        if let selectionID {
            batch?.results[selectionID]?.message = message
            return
        }
        if results[projectUID]?[source]?.state == "connect_required" {
            results[projectUID]?[source]?.message = message
        }
        let targetID = StatusSyncTarget.ID(projectUID: projectUID, source: source)
        if batch?.results[targetID]?.state == "connect_required" {
            batch?.results[targetID]?.message = message
        }
    }

    private nonisolated static func run<Response: Decodable>(
        _ response: Response.Type, action: String, source: StatusSyncSource, projectUID: String? = nil,
        script: URL?, python: String, liteRoot: String, configDirectory: String? = nil,
        request: Data? = nil, timeout: TimeInterval = 60, recoverFolders: Bool = false
    ) throws -> Response {
        var arguments = [String]()
        if let projectUID { arguments += ["--project-uid", projectUID] }
        if recoverFolders { arguments.append("--recover-folders") }
        arguments += [action, "--source", source.rawValue]
        let data = try helperOutput(script: script, python: python, liteRoot: liteRoot,
                                    configDirectory: configDirectory, arguments: arguments,
                                    request: request, timeout: timeout)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let result = try? decoder.decode(response, from: data) else {
            if action.hasPrefix("folder-"), let failure = try? decoder.decode(StatusSyncResult.self, from: data) {
                throw SyncError.folderUnavailable(failure.message)
            }
            throw SyncError.invalidResponse
        }
        return result
    }

    private nonisolated static func helperOutput(
        script: URL?, python: String, liteRoot: String, configDirectory: String?,
        arguments: [String], request: Data? = nil, timeout: TimeInterval
    ) throws -> Data {
        guard let script else { throw SyncError.helperUnavailable }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        var prefix = ["-B", script.path]
        if let configDirectory, !configDirectory.isEmpty {
            prefix += ["--config-dir", configDirectory]
        }
        process.arguments = prefix + arguments
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONPATH"] = liteRoot
        environment["DLITE_ROOT"] = liteRoot
        environment["DLITE_HOME"] = configDirectory
        process.environment = environment

        let standardOutput = Pipe()
        process.standardOutput = standardOutput
        process.standardError = FileHandle.nullDevice
        let standardInput = request.map { _ in Pipe() }
        if let standardInput {
            process.standardInput = standardInput
        } else {
            process.standardInput = FileHandle.nullDevice
        }
        try process.run()

        let terminateOnTimeout = DispatchWorkItem {
            if process.isRunning { process.terminate() }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: terminateOnTimeout)
        defer { terminateOnTimeout.cancel() }
        if let request, let standardInput {
            try standardInput.fileHandleForWriting.write(contentsOf: request)
            try standardInput.fileHandleForWriting.close()
        }
        let data = standardOutput.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationReason != .uncaughtSignal else { throw SyncError.interrupted }
        return data
    }

    private enum SyncError: LocalizedError {
        case emptySelection
        case helperUnavailable
        case interrupted
        case invalidResponse
        case folderUnavailable(String)

        var errorDescription: String? {
            switch self {
            case .emptySelection: "Select at least one simulation to check."
            case .helperUnavailable: "This build is missing the run status helper."
            case .interrupted: "The run status request timed out or was interrupted."
            case .invalidResponse: "DLite could not read the run status response."
            case .folderUnavailable(let message): message
            }
        }
    }
}
