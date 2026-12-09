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

    var progressLabel: String {
        switch self {
        case .database: "Checking Perlmutter status"
        case .folders: "Verifying run folders"
        case .polaris: "Checking Polaris status"
        }
    }

    var machineID: String { self == .polaris ? "polaris" : "perlmutter" }
    var machineName: String { self == .polaris ? "Polaris" : "Perlmutter" }

    var actionTitle: String {
        switch self {
        case .database: "Check Perlmutter status"
        case .folders: "Verify simulation folders"
        case .polaris: "Check Polaris status"
        }
    }

    var resultTitle: String {
        switch self {
        case .database: "Remote pool databases"
        case .folders: "Simulation folders and Slurm"
        case .polaris: "PBS on Polaris"
        }
    }
}

struct StatusSyncTarget: Identifiable {
    struct ID: Hashable {
        let projectUID: String
        let source: StatusSyncSource
    }

    let projectUID: String
    let projectName: String
    let source: StatusSyncSource

    var id: ID { ID(projectUID: projectUID, source: source) }
}

struct StatusSyncBatch {
    let targets: [StatusSyncTarget]
    var results: [StatusSyncTarget.ID: StatusSyncResult] = [:]

    var completed: Int { results.count }
    var isRunning: Bool { completed < targets.count }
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
    let unreadablePools: Int?

    var needsReview: Bool {
        if (unverified ?? skipped ?? 0) > 0 || (unreadablePools ?? 0) > 0 { return true }
        // Folder and PBS checks report zero candidates explicitly when there is no work to verify.
        if state == "unavailable", checked == 0, unverified == 0 { return false }
        return state != "applied"
    }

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
        unreadablePools = nil
    }
}

@MainActor
final class StatusSyncStore: ObservableObject {
    @Published private(set) var results: [String: [StatusSyncSource: StatusSyncResult]] = [:]
    @Published private(set) var operations: [String: StatusSyncSource] = [:]
    @Published private(set) var polarisConnected = false
    @Published private(set) var batch: StatusSyncBatch?
    @Published private(set) var isSavingReview = false
    @Published private(set) var reviewError: String?

    private struct ConnectionResult: Decodable { let state: String }
    private struct ReviewRequest: Encodable {
        let runUid: String?
        let poolUid: String?
        let databasePath: String
        let version: String
        let decision: String
        let note: String
    }
    private var checkingPolarisConnection = false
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
        guard batch?.isRunning != true, operations[projectUID] == nil else { return }
        startRefresh(projectUID: projectUID, source: source)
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

    private func saveReview(projectUID: String, request: ReviewRequest) {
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
                return try Self.run(StatusSyncResult.self, action: "review", source: .database,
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

    func refreshAll(_ targets: [StatusSyncTarget]) {
        guard !targets.isEmpty, batch?.isRunning != true, operations.isEmpty else { return }
        var seen = Set<StatusSyncTarget.ID>()
        batch = StatusSyncBatch(targets: targets.filter { seen.insert($0.id).inserted })
        refreshNextTarget()
    }

    private func refreshNextTarget() {
        guard let batch, batch.isRunning else { return }
        let target = batch.targets[batch.completed]
        startRefresh(projectUID: target.projectUID, source: target.source) { [weak self] result in
            guard let self else { return }
            self.batch?.results[target.id] = result
            self.refreshNextTarget()
        }
    }

    private func startRefresh(
        projectUID: String, source: StatusSyncSource, completion: ((StatusSyncResult) -> Void)? = nil
    ) {
        operations[projectUID] = source
        results[projectUID]?[source] = nil
        let script = self.script
        let python = self.python
        let liteRoot = self.liteRoot
        let configDirectory = self.configDirectory
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = Result {
                try Self.run(StatusSyncResult.self, action: "refresh", source: source, projectUID: projectUID,
                             script: script, python: python, liteRoot: liteRoot, configDirectory: configDirectory)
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
                self.results[projectUID, default: [:]][source] = result
                if source == .polaris, result.state == "connect_required" {
                    self.polarisConnected = false
                }
                if (result.recorded ?? 0) > 0 { self.onRecorded() }
                completion?(result)
            }
        }
    }

    func probePolarisConnection() {
        guard !checkingPolarisConnection else { return }
        checkingPolarisConnection = true
        let script = self.script
        let python = self.python
        let liteRoot = self.liteRoot
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let result = try? Self.run(ConnectionResult.self, action: "connection", source: .polaris,
                                       script: script, python: python, liteRoot: liteRoot, timeout: 15)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.checkingPolarisConnection = false
                self.polarisConnected = result?.state == "connected"
            }
        }
    }

    func updateConnectionMessage(projectUID: String, source: StatusSyncSource, message: String) {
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
        request: Data? = nil, timeout: TimeInterval = 60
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
        process.arguments = arguments + [action, "--source", source.rawValue]
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONPATH"] = liteRoot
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
        case helperUnavailable
        case interrupted
        case invalidResponse

        var errorDescription: String? {
            switch self {
            case .helperUnavailable: "This build is missing the run status helper."
            case .interrupted: "The run status request timed out or was interrupted."
            case .invalidResponse: "Datamak could not read the run status response."
            }
        }
    }
}
