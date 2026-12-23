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
        case .aurora: "Prepared jobs on Aurora"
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
    }
}

@MainActor
final class StatusSyncStore: ObservableObject {
    @Published private(set) var results: [String: [StatusSyncSource: StatusSyncResult]] = [:]
    @Published private(set) var runChecks: [String: (key: SimulationKey, result: StatusSyncResult?)] = [:]
    @Published private(set) var operations: [String: StatusSyncSource] = [:]
    @Published private(set) var batch: StatusSyncBatch?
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
    private let python: String
    private let liteRoot: String
    private let configDirectory: String?
    private let onRecorded: () -> Void

    init(bundle: Bundle, python: String, liteRoot: String, configDirectory: String?, onRecorded: @escaping () -> Void) {
        script = bundle.url(forResource: "status_sync", withExtension: "py")
        self.python = python
        self.liteRoot = liteRoot
        self.configDirectory = configDirectory
        self.onRecorded = onRecorded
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
        batch = StatusSyncBatch(targets: targets.filter { seen.insert($0.id).inserted }, automatic: automatic)
        refreshNextTarget()
    }

    private func refreshNextTarget() {
        guard let batch, batch.isRunning else { return }
        let target = batch.targets[batch.completed]
        startRefresh(projectUID: target.projectUID, source: target.source,
                     automatic: batch.automatic, selection: target.selection) { [weak self] result in
            guard let self else { return }
            self.batch?.results[target.id] = result
            self.refreshNextTarget()
        }
    }

    private func startRefresh(
        projectUID: String, source: StatusSyncSource, automatic: Bool = false,
        run: (key: SimulationKey, machine: String)? = nil, selection: StatusSyncSelection? = nil,
        recoverFolders: Bool = false,
        completion: ((StatusSyncResult) -> Void)? = nil
    ) {
        operations[projectUID] = source
        runChecks[projectUID] = run.map { ($0.key, nil) }
        if source != .selection { results[projectUID]?[source] = nil }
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
                self.operations[projectUID] = nil
                let result: StatusSyncResult
                switch outcome {
                case .success(let response):
                    result = response
                case .failure(let error):
                    result = StatusSyncResult(error: error, source: source)
                }
                if let run {
                    self.runChecks[projectUID] = (run.key, result)
                } else if selection == nil {
                    self.results[projectUID, default: [:]][source] = result
                }
                // Only a project-wide database check supersedes all prior worker reports.
                if source == .database { self.poolReports[projectUID] = [:] }
                for report in result.reportedActive ?? [] {
                    self.poolReports[projectUID, default: [:]][report.uid] = report
                }
                if (result.recorded ?? 0) > 0 { self.onRecorded() }
                completion?(result)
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
        guard let script else { throw SyncError.helperUnavailable }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        var arguments = ["-B", script.path]
        if let projectUID {
            arguments += ["--project-uid", projectUID]
        }
        if let configDirectory, !configDirectory.isEmpty {
            arguments += ["--config-dir", configDirectory]
        }
        if recoverFolders { arguments.append("--recover-folders") }
        process.arguments = arguments + [action, "--source", source.rawValue]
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
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let result = try? decoder.decode(response, from: data) else {
            throw SyncError.invalidResponse
        }
        return result
    }

    private enum SyncError: LocalizedError {
        case emptySelection
        case helperUnavailable
        case interrupted
        case invalidResponse

        var errorDescription: String? {
            switch self {
            case .emptySelection: "Select at least one simulation to check."
            case .helperUnavailable: "This build is missing the run status helper."
            case .interrupted: "The run status request timed out or was interrupted."
            case .invalidResponse: "DLite could not read the run status response."
            }
        }
    }
}
