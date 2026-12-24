import AppKit
import Combine

struct RemoteQuota: Codable {
    let scope: String
    let usedBytes: Int64
    let limitBytes: Int64

    var isHome: Bool { scope == "Home" || scope.hasPrefix("Home · ") }
    var isArchive: Bool { scope == "HPSS" || scope.hasPrefix("HPSS · ") }
    var usageFraction: Double? {
        guard usedBytes >= 0, limitBytes > 0 else { return nil }
        return Double(usedBytes) / Double(limitBytes)
    }
}

struct RemoteQuotaResult: Codable {
    let state: String
    let message: String
    let sshHost: String?
    let connectArgs: [String]?
    let observedAt: String?
    let quotas: [RemoteQuota]
    var tracking: JobTracking?
}

struct StorageQuotaSummary {
    let label: String
    let reading: RemoteQuota?
    let isRecorded: Bool

    static func summaries(machine: MachineSnapshot, remote: RemoteQuotaResult?) -> [Self] {
        let homeScopes: Set<String> = [
            "home", "/home", "agile-home", "/lus/agile", "/lus/agile/home",
            "gecko-home", "/lus/gecko", "/lus/gecko/home",
        ]
        let workLabel: String
        let workScopes: Set<String>
        switch machine.id {
        case "perlmutter":
            workLabel = "Scratch"
            workScopes = ["scratch", "pscratch", "/pscratch"]
        case "polaris":
            workLabel = "/grand"
            workScopes = ["grand", "/grand", "/lus/grand", "/lus/grand/projects"]
        case "aurora":
            workLabel = "/flare"
            workScopes = ["flare", "/flare", "/lus/flare", "/lus/flare/projects"]
        default:
            let scope = machine.storageScope.map(filesystem)
            if let scope, !homeScopes.contains(scope) {
                workLabel = machine.storageScope ?? "Filesystem"
                workScopes = [scope]
            } else {
                workLabel = "Filesystem"
                workScopes = []
            }
        }

        let recorded: RemoteQuota?
        if let scope = machine.storageScope, let used = machine.quotaUsedBytes, let limit = machine.quotaLimitBytes {
            recorded = RemoteQuota(scope: scope, usedBytes: used, limitBytes: limit)
        } else {
            recorded = nil
        }
        return [("Home", homeScopes), (workLabel, workScopes)].map { label, scopes in
            let readings = remote?.quotas.filter { scopes.contains(filesystem($0.scope)) } ?? []
            if readings.isEmpty, let recorded, scopes.contains(filesystem(recorded.scope)),
               recorded.usedBytes >= 0, recorded.limitBytes > 0 {
                return Self(label: label, reading: recorded, isRecorded: true)
            }
            let reading = readings.filter { $0.usedBytes >= 0 && $0.limitBytes > 0 }.max {
                Double($0.usedBytes) / Double($0.limitBytes) < Double($1.usedBytes) / Double($1.limitBytes)
            }
            return Self(label: label, reading: reading, isRecorded: false)
        }
    }

    private static func filesystem(_ scope: String) -> String {
        let value = scope.split(separator: "·").last.map(String.init) ?? scope
        return value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }
}

@MainActor
final class RemoteQuotaStore: ObservableObject {
    @Published private(set) var results: [String: RemoteQuotaResult] = [:]
    @Published private(set) var refreshing: Set<String> = []

    private static let loginHosts = [
        "polaris": "polaris.alcf.anl.gov",
        "aurora": "aurora.alcf.anl.gov",
        "perlmutter": "perlmutter.nersc.gov",
    ]
    private let script: URL?
    private let python: String
    private let environment: [String: String]
    private let jobTracking: JobTrackingStore
    private let defaults: UserDefaults
    private let enabled: Bool

    init(bundle: Bundle, python: String, enabled: Bool, liteRoot: String, configDirectory: String?,
         jobTracking: JobTrackingStore,
         defaults: UserDefaults = UserDefaults(suiteName: "org.datamak.lite.remote-quotas") ?? .standard) {
        self.python = python
        self.enabled = enabled
        self.jobTracking = jobTracking
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONPATH"] = liteRoot
        environment["DLITE_ROOT"] = liteRoot
        environment["DLITE_HOME"] = configDirectory
        self.environment = environment
        self.defaults = defaults
        script = bundle.url(forResource: "remote_quota", withExtension: "py")
        guard enabled else { return }
        for machineID in Self.loginHosts.keys {
            if let data = defaults.data(forKey: machineID),
               let cached = try? JSONDecoder().decode(RemoteQuotaResult.self, from: data) {
                results[machineID] = cached
            }
        }
    }

    func supports(machineID: String) -> Bool {
        enabled && Self.loginHosts[machineID] != nil
    }

    var supportedMachines: [String] { enabled ? Self.loginHosts.keys.sorted() : [] }

    func refresh(machineID: String) {
        guard supports(machineID: machineID), refreshing.insert(machineID).inserted else { return }
        let script = self.script
        let python = self.python
        let environment = self.environment
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = Result { try Self.read(script: script, python: python, machineID: machineID,
                                                 environment: environment) }
            DispatchQueue.main.async { [weak self] in
                self?.finish(machineID: machineID, outcome: outcome)
            }
        }
    }

    func connect(machineID: String) {
        guard let previous = results[machineID], previous.state == "connect_required",
              let login = openLogin(machineID: machineID, sshHost: previous.sshHost, connectArgs: previous.connectArgs)
        else { return }
        let message = login.opened
            ? "Finish signing in, then use Refresh to check the quota."
            : "Open Terminal and run \(login.command), then use Refresh."
        results[machineID] = RemoteQuotaResult(state: previous.state, message: message,
                                               sshHost: login.destination, connectArgs: previous.connectArgs,
                                               observedAt: previous.observedAt,
                                               quotas: previous.quotas)
    }

    func openLogin(machineID: String, sshHost: String?, connectArgs: [String]?)
        -> (opened: Bool, destination: String, command: String)? {
        guard enabled, let host = Self.loginHosts[machineID] else { return nil }
        // Use only the known facility login or its local SSH alias.
        let destination = sshHost == machineID ? machineID : host
        let dedicated = connectArgs == ["-M", "-o", "ControlPath=~/.ssh/datamak-%C", destination]
        let command = dedicated ? "ssh -M -o ControlPath=~/.ssh/datamak-%C \(destination)" : "ssh \(destination)"
        return (openConnection(to: destination, dedicated: dedicated), destination, command)
    }

    private func openConnection(to destination: String, dedicated: Bool) -> Bool {
        if !dedicated {
            return URL(string: "ssh://\(destination)").map { NSWorkspace.shared.open($0) } ?? false
        }

        let files = FileManager.default
        let launcher = files.temporaryDirectory.appendingPathComponent("DLite Login \(UUID()).command")
        let command = """
        #!/bin/sh
        /bin/rm -f -- "$0"
        exec /usr/bin/ssh -M -o 'ControlPath=~/.ssh/datamak-%C' \(destination)
        """
        do {
            try Data(command.utf8).write(to: launcher, options: .atomic)
            try files.setAttributes([.posixPermissions: 0o700], ofItemAtPath: launcher.path)
            if NSWorkspace.shared.open(launcher) { return true }
        } catch {}
        try? files.removeItem(at: launcher)
        return false
    }

    private func finish(machineID: String, outcome: Result<RemoteQuotaResult, Error>) {
        refreshing.remove(machineID)
        let result: RemoteQuotaResult
        switch outcome {
        case .success(var response):
            jobTracking.receive(response.tracking)
            // Quota cache entries must never replay account offers or update requests.
            response.tracking = nil
            result = response
        case .failure(let error):
            result = RemoteQuotaResult(state: "unavailable", message: error.localizedDescription,
                                       sshHost: nil, connectArgs: nil, observedAt: nil, quotas: [])
        }

        if result.state == "ok", let data = try? JSONEncoder().encode(result) {
            defaults.set(data, forKey: machineID)
        }
        let previous = results[machineID]
        results[machineID] = RemoteQuotaResult(
            state: result.state, message: result.message, sshHost: result.sshHost, connectArgs: result.connectArgs,
            observedAt: result.observedAt ?? previous?.observedAt,
            quotas: result.state == "ok" ? result.quotas : previous?.quotas ?? []
        )
    }

    private nonisolated static func read(script: URL?, python: String, machineID: String,
                                         environment: [String: String]) throws -> RemoteQuotaResult {
        guard let script else { throw QuotaError.helperUnavailable }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.environment = environment
        process.arguments = ["-B", script.path, "--machine", machineID]
        let output = Pipe()
        process.standardInput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.standardOutput = output
        try process.run()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw QuotaError.refreshFailed }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let result = try? decoder.decode(RemoteQuotaResult.self, from: data) else {
            throw QuotaError.refreshFailed
        }
        return result
    }

    private enum QuotaError: LocalizedError {
        case helperUnavailable
        case refreshFailed

        var errorDescription: String? {
            switch self {
            case .helperUnavailable: "This build is missing the remote quota helper."
            case .refreshFailed: "DLite could not read the quota response."
            }
        }
    }
}
