import AppKit
import SwiftUI
import UniformTypeIdentifiers

private typealias DashboardState<Value> = SwiftUI.State<Value>

enum RecordSortOrder: String {
    case alphabetical = "A–Z", reverseAlphabetical = "Z–A"
    case oldestFirst = "Oldest first", newestFirst = "Newest first"

    static let preferenceKey = "DLiteRecordSortOrder"

    var isChronological: Bool { self == .oldestFirst || self == .newestFirst }
    var nextNameOrder: Self { self == .alphabetical ? .reverseAlphabetical : .alphabetical }
    var nextDateOrder: Self { self == .newestFirst ? .oldestFirst : .newestFirst }

    func sorted<Item, Timestamp: Comparable>(
        _ items: [Item], name: (Item) -> String, date: (Item) -> Timestamp?
    ) -> [Item] {
        items.map { (item: $0, name: name($0), date: isChronological ? date($0) : nil) }.sorted { left, right in
            if isChronological {
                switch (left.date, right.date) {
                case let (first?, second?) where first != second:
                    return self == .oldestFirst ? first < second : first > second
                case (_?, nil): return true
                case (nil, _?): return false
                default: break
                }
            }
            let order = left.name.localizedStandardCompare(right.name)
            return self == .reverseAlphabetical ? order == .orderedDescending : order == .orderedAscending
        }.map(\.item)
    }
}

struct RecordSortButtons: View {
    @Binding var order: RecordSortOrder

    var body: some View {
        HStack(spacing: 3) {
            sortButton("Sort by name", selected: !order.isChronological, next: order.nextNameOrder) {
                Text(order == .reverseAlphabetical ? "Z–A" : "A–Z")
                    .font(.caption2.weight(.semibold))
            }
            sortButton("Sort by date", selected: order.isChronological, next: order.nextDateOrder) {
                HStack(spacing: 2) {
                    Image(systemName: "clock").font(.system(size: 11))
                    if order.isChronological {
                        Image(systemName: order == .oldestFirst ? "chevron.up" : "chevron.down")
                            .font(.system(size: 6, weight: .semibold))
                    }
                }
            }
        }
        .fixedSize()
    }

    private func sortButton<Content: View>(
        _ title: String, selected: Bool, next: RecordSortOrder, @ViewBuilder label: () -> Content
    ) -> some View {
        Button {
            order = next
        } label: {
            label()
                .foregroundStyle(selected ? Color.primary : Color.secondary)
                .frame(width: 24, height: 20)
                .background(selected ? Color.primary.opacity(0.08) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
        .accessibilityValue(selected ? order.rawValue : "")
        .accessibilityAddTraits(selected ? .isSelected : [])
        .help(selected ? "Reverse order to \(next.rawValue)" : "\(title) · \(next.rawValue)")
    }
}

struct SchedulerSource: Decodable, Equatable, Identifiable {
    let machine: String
    let owner: String?
    let checkedAt: String?
    let complete: Bool
    let stale: Bool
    let message: String?
    var id: String { machine }
}

struct SchedulerJob: Decodable, Equatable, Identifiable {
    struct Link: Decodable, Equatable, Hashable {
        let projectUid: String
        let targetUid: String
        let targetName: String
        let targetKind: String
    }

    let key: String
    let machine: String
    let owner: String
    let jobId: String
    let jobName: String
    let state: String
    let status: String
    let stale: Bool
    let checkedAt: String
    let links: [Link]
    let queue: String?
    let nodes: Int?
    let walltime: String?
    let elapsed: String?
    let dependency: String?
    let reason: String?
    let submittedAt: String?
    let startedAt: String?
    let endedAt: String?
    let estimatedStart: String?
    let exitCode: Int?

    var id: String { key }
    var shortID: String { jobId.components(separatedBy: ".").first ?? jobId }
    var ended: Bool { endedAt != nil || ["Completed", "Failed", "Terminated"].contains(status) }
    var label: String { stale && !ended ? "Unknown" : status }

    var priority: Int {
        if ended { return 6 }
        switch label {
        case "Running": return 0
        case "Finishing": return 1
        case "Pending": return 2
        case "Held": return 3
        case "Suspended": return 4
        default: return 5
        }
    }

    static func byStatus(_ lhs: Self, _ rhs: Self) -> Bool {
        if lhs.priority != rhs.priority { return lhs.priority < rhs.priority }
        if lhs.ended && lhs.endedAt != rhs.endedAt { return (lhs.endedAt ?? "") > (rhs.endedAt ?? "") }
        if lhs.submittedAt != rhs.submittedAt { return (lhs.submittedAt ?? "") < (rhs.submittedAt ?? "") }
        return lhs.id < rhs.id
    }
}

private enum JobFilter: String, CaseIterable {
    case all = "Jobs", running = "Running", pending = "Pending", held = "Held", ended = "Ended", other = "Other"

    var symbol: String? {
        switch self {
        case .all: nil
        case .running: "play.fill"
        case .pending: "clock"
        case .held: "pause.fill"
        case .ended: "stop.fill"
        case .other: "questionmark.circle"
        }
    }

    func includes(_ job: SchedulerJob) -> Bool {
        if self == .all { return true }
        if job.ended { return self == .ended }
        if self == .other { return !["Running", "Pending", "Held"].contains(job.label) }
        return job.label == rawValue
    }
}

private enum JobWindow: Int, CaseIterable {
    case week = 168, twoDays = 48, day = 24, active = 0

    var title: String {
        switch self {
        case .week: "7 days"
        case .twoDays: "48 h"
        case .day: "24 h"
        case .active: "Active"
        }
    }

    func includes(_ job: SchedulerJob, since cutoff: Date) -> Bool {
        guard job.ended else { return true }
        guard self != .active else { return false }
        // Unknown end times remain visible so a missing timestamp never implies a confirmed exit date.
        guard let end = job.endedAt, let time = try? Date.ISO8601FormatStyle().parse(end) else { return true }
        return time >= cutoff
    }
}

// Job links are scoped by project. Deduplicate shared pools by database and UID only after filtering.
private struct SchedulerSelection {
    let sources: [SchedulerSource]
    let jobs: [SchedulerJob]
    var byTarget = [SimulationKey: [SchedulerJob]]()
    var matchingRuns = Set<SimulationKey>()

    init(snapshot: Snapshot, filters: SimulationFeedFilters, window: JobWindow, state: JobFilter,
         now: Date = Date()) {
        let cutoff = now.addingTimeInterval(-Double(window.rawValue) * 3600)
        let projects = snapshot.projects.filter { filters.projects?.contains($0.uid) ?? true }
        let byUID = Dictionary(projects.map { ($0.uid, $0) }, uniquingKeysWith: { first, _ in first })
        sources = (snapshot.jobSources ?? []).filter { filters.machines?.contains($0.machine) ?? true }
        jobs = (snapshot.schedulerJobs ?? []).filter { job in
            (filters.machines?.contains(job.machine) ?? true) &&
                (filters.projects == nil || job.links.contains { byUID[$0.projectUid] != nil }) &&
                window.includes(job, since: cutoff)
        }.sorted(by: SchedulerJob.byStatus)
        for job in jobs {
            let keys = Set(job.links.compactMap { byUID[$0.projectUid]?.simulationKey($0.targetUid) })
            for key in keys {
                byTarget[key, default: []].append(job)
                if state.includes(job) { matchingRuns.insert(key) }
            }
        }
        // Filter on the allocation even when no worker has claimed a simulation yet.
        guard state != .all else { return }
        for project in projects {
            for pool in project.poolGroups ?? [] where matchingRuns.contains(project.simulationKey(pool.uid)) {
                matchingRuns.formUnion(pool.memberUids.map(project.simulationKey))
            }
        }
    }
}

struct Snapshot: Decodable, Equatable {
    let generatedAt: String
    let mode: String
    let projects: [ProjectSnapshot]
    let machines: [MachineSnapshot]
    let alerts: [SnapshotAlert]
    let hpcStatus: String
    let databaseBytes: Int64?
    let agentUsageEnabled: Bool?
    let schedulerJobs: [SchedulerJob]?
    let jobSources: [SchedulerSource]?

    var hasAttention: Bool { !alerts.isEmpty || projects.contains { $0.needsReview } }

    var simulationFeed: [SimulationEntry] { simulationFeed(in: nil) }

    func simulationFeed(in projectUIDs: Set<String>?) -> [SimulationEntry] {
        let visibleProjects = projects.filter { projectUIDs?.contains($0.uid) ?? true }
        var seen = Set<SimulationKey>()
        let entries: [SimulationEntry] = visibleProjects.sorted(by: { $0.name.localizedStandardCompare($1.name) == .orderedAscending }).flatMap { project in
            (project.simulations ?? []).compactMap { simulation in
                let key = project.simulationKey(simulation.uid)
                return seen.insert(key).inserted ? SimulationEntry(id: key, project: project, run: simulation) : nil
            }
        }
        return entries.sorted { left, right in
            if left.sortDate != right.sortDate {
                return (left.sortDate ?? .distantPast) > (right.sortDate ?? .distantPast)
            }
            let nameOrder = left.run.name.localizedStandardCompare(right.run.name)
            if nameOrder != .orderedSame { return nameOrder == .orderedAscending }
            return (left.id.database, left.id.uid) < (right.id.database, right.id.uid)
        }
    }

    func groupedSimulationFeed(_ entries: [SimulationEntry], in projectUIDs: Set<String>?) -> [SimulationFeedRow] {
        var pools = [SimulationKey: ProjectPool]()
        var poolForRun = [SimulationKey: SimulationKey]()
        // Filters control the visible rows. The badge covers the entire pool across selected projects.
        var allMembers = [SimulationKey: [String: ProjectSimulation]]()
        for project in projects.sorted(by: { $0.uid < $1.uid }) where projectUIDs?.contains(project.uid) ?? true {
            let runs = Dictionary(uniqueKeysWithValues: (project.simulations ?? []).map { ($0.uid, $0) })
            for pool in (project.poolGroups ?? []).sorted(by: { $0.uid < $1.uid }) {
                let key = project.simulationKey(pool.uid)
                pools[key] = pools[key] ?? pool
                for memberUID in pool.memberUids {
                    let member = project.simulationKey(memberUID)
                    poolForRun[member] = poolForRun[member] ?? key
                    if let run = runs[memberUID] { allMembers[key, default: [:]][memberUID] = run }
                }
            }
        }

        var members = [SimulationKey: [SimulationEntry]]()
        for entry in entries {
            if let key = poolForRun[entry.id] { members[key, default: []].append(entry) }
        }
        var shown = Set<SimulationKey>()
        return entries.compactMap { entry -> SimulationFeedRow? in
            guard let key = poolForRun[entry.id], let pool = pools[key],
                  let all = allMembers[key], let runs = members[key] else {
                return .simulation(entry)
            }
            return shown.insert(key).inserted ? .pool(key, pool, members: Array(all.values), matching: runs) : nil
        }
    }

    var finishedSimulationKeys: Set<SimulationKey> {
        Set(simulationFeed.filter { $0.run.isFinished }.map(\.id))
    }

    func newlyFinishedSimulationKeys(since previous: Snapshot) -> Set<SimulationKey> {
        let unfinished = Set(previous.simulationFeed.filter { !$0.run.isFinished }.map(\.id))
        return finishedSimulationKeys.intersection(unfinished)
    }

    func statusSyncTargets(activeOnly: Bool = false) -> [StatusSyncTarget] {
        // A Perlmutter poll checks both pools and standalone Slurm jobs in one plan.
        let sources: [StatusSyncSource] = activeOnly ? [.database, .polaris, .aurora] :
            [.database, .folders, .polaris, .aurora]
        return sources.flatMap { source in
            projects.compactMap { project in
                guard project.supportsSyncSource(source) ||
                    (activeOnly && source == .database && project.supportsFolderStatusVerification) else { return nil }
                if activeOnly && !project.hasPreparedJobs(for: source) {
                    let site = source.machineName.lowercased()
                    let hasRuns = (project.simulations ?? []).contains { run in
                        run.disposition == nil && (run.machineID ?? site) == site &&
                            (run.awaitsRemoteCheck || run.status.lowercased() == "interrupted")
                    }
                    // Job entities are separate from simulations. The local planner
                    // checks their site and eligibility before contacting PBS.
                    let hasJobs = (source == .polaris || source == .aurora) &&
                        project.catalog?.contains { $0.kind == "job" } == true
                    guard hasRuns || hasJobs else { return nil }
                }
                return StatusSyncTarget(projectUID: project.uid, projectName: project.name, source: source)
            }
        }
    }
}

struct SimulationKey: Hashable {
    let database: String
    let uid: String
}

enum SimulationFeedRow: Identifiable {
    case simulation(SimulationEntry)
    case pool(SimulationKey, ProjectPool, members: [ProjectSimulation], matching: [SimulationEntry])

    enum ID: Hashable { case simulation(SimulationKey), pool(SimulationKey) }

    var id: ID {
        switch self {
        case .simulation(let entry): .simulation(entry.id)
        case .pool(let key, _, _, _): .pool(key)
        }
    }

    var name: String {
        switch self {
        case .simulation(let entry): entry.run.name
        case .pool(_, let pool, _, _): pool.name
        }
    }

    var sortDate: Date? {
        switch self {
        case .simulation(let entry): entry.sortDate
        case .pool(_, _, _, let matching): matching.compactMap(\.sortDate).max()
        }
    }
}

struct SimulationEntry: Identifiable {
    let id: SimulationKey
    let project: ProjectSnapshot
    let run: ProjectSimulation
    let sortDate: Date?

    var code: String { run.kind ?? "Unspecified" }
    var machineID: String { run.machineID ?? "" }
    var machine: String { run.machineName ?? run.machineID ?? "Unspecified" }

    init(id: SimulationKey, project: ProjectSnapshot, run: ProjectSimulation) {
        self.id = id
        self.project = project
        self.run = run
        sortDate = run.sortDate.flatMap { timestamp in
            (try? Date.ISO8601FormatStyle().parse(timestamp))
                ?? (try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(timestamp))
        }
    }
}

struct SimulationFeedFilters {
    var projects: Set<String>?
    var codes: Set<String>?
    var machines: Set<String>?
    var useDateRange = false
    var dateFrom = Calendar.current.date(byAdding: .day, value: -7, to: Calendar.current.startOfDay(for: Date()))
        ?? Calendar.current.startOfDay(for: Date())
    var dateThrough = Calendar.current.startOfDay(for: Date())

    var advancedCount: Int {
        (codes == nil ? 0 : 1) + (useDateRange ? 1 : 0)
    }

    func includes(_ entry: SimulationEntry, calendar: Calendar = .current) -> Bool {
        guard codes?.contains(entry.code) ?? true, machines?.contains(entry.machineID) ?? true else { return false }
        guard useDateRange else { return true }
        let start = calendar.startOfDay(for: dateFrom)
        let lastDay = calendar.startOfDay(for: dateThrough)
        guard let activity = entry.sortDate, start <= lastDay,
              let end = calendar.date(byAdding: .day, value: 1, to: lastDay) else { return false }
        return activity >= start && activity < end
    }
}

private struct ChecklistChoice: Identifiable {
    let id: String
    let name: String

    static func byName(_ left: Self, _ right: Self) -> Bool {
        left.name.localizedStandardCompare(right.name) == .orderedAscending
    }
}

private struct FilterChecklist: View {
    let options: [ChecklistChoice]
    @Binding var selected: Set<String>?

    private var allIDs: Set<String> { Set(options.map(\.id)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Button("All") { selected = nil }
                    .buttonStyle(.borderless)
                    .help("Select all")
                Spacer()
                if let selected {
                    Text("\(selected.intersection(allIDs).count.formatted()) selected")
                        .foregroundStyle(.secondary)
                } else {
                    Text("All selected").foregroundStyle(.secondary)
                }
            }
            Divider()
            ScrollView {
                LazyVStack(spacing: 3) {
                    ForEach(options) { option in
                        HStack(spacing: 10) {
                            Toggle(isOn: selection(for: option.id)) {
                                Text(option.name).lineLimit(2)
                            }
                            .toggleStyle(.checkbox)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            Button("Only") { selected = options.count == 1 ? nil : [option.id] }
                                .buttonStyle(.borderless)
                                .help("Show only \(option.name)")
                                .accessibilityLabel("Show only \(option.name)")
                        }
                        .frame(minHeight: 27)
                    }
                }
                .padding(.trailing, 4)
            }
            .frame(height: CGFloat(min(options.count, 8) * 32))
        }
        .font(.callout)
        .controlSize(.small)
    }

    private func selection(for id: String) -> Binding<Bool> {
        Binding(get: { selected?.contains(id) ?? true }, set: { enabled in
            let all = allIDs
            var updated = selected?.intersection(all) ?? all
            if enabled { updated.insert(id) } else { updated.remove(id) }
            selected = updated == all ? nil : updated
        })
    }
}

struct ProjectSnapshot: Decodable, Equatable, Identifiable {
    let uid: String
    let name: String
    let isDatamakDatabase: Bool?
    let isTreasurer: Bool?
    let isPrivate: Bool?
    let profilePath: String?
    let databasePath: String?
    let databaseKey: String?
    var databaseBytes: Int64?
    var databaseShared: Bool?
    var updatedAt: String?
    var checkedAt: String?
    let machines: [String]
    let running: Int?
    let pending: Int?
    let completed: Int?
    let successful: Int?
    let dismissed: Int?
    let stale: Int?
    let attention: Int?
    let countKind: String?
    let state: String
    let message: String?
    let simulations: [ProjectSimulation]?
    let simulationPools: [ProjectSimulation]?
    let poolGroups: [ProjectPool]?
    let hasPerlmutterPools: Bool?
    let preparedSites: [String]?
    let catalog: [ProjectCatalogObject]?

    var id: String { uid }
    var projectIcon: Image {
        if isTreasurer == true { return Image(systemName: "dollarsign.circle") }
        if isDatamakDatabase == true { return Image(nsImage: datamakProjectMark).renderingMode(.template) }
        return Image(systemName: "folder")
    }
    var needsReview: Bool { state == "attention" || state == "unavailable" || (attention ?? 0) > 0 }

    func simulationKey(_ runUID: String) -> SimulationKey {
        SimulationKey(database: databaseKey ?? databasePath ?? uid, uid: runUID)
    }

    var supportsStatusSync: Bool {
        hasPerlmutterPools == true
    }

    var supportsFolderStatusVerification: Bool {
        simulations?.contains { simulation in
            guard simulation.awaitsRemoteCheck else { return false }
            if let machine = simulation.machineName {
                return machine.caseInsensitiveCompare("Perlmutter") == .orderedSame
            }
            return hasPerlmutter
        } ?? false
    }

    var supportsPolarisStatusSync: Bool {
        machines.contains { $0.caseInsensitiveCompare("Polaris") == .orderedSame }
    }

    func hasPreparedJobs(for source: StatusSyncSource) -> Bool {
        // The database check covers Perlmutter preparations, including standalone runs.
        source != .folders && source != .selection && preparedSites?.contains(source.machineName.lowercased()) == true
    }

    func supportsSyncSource(_ source: StatusSyncSource) -> Bool {
        if hasPreparedJobs(for: source) { return true }
        switch source {
        case .database: return supportsStatusSync
        case .folders: return supportsFolderStatusVerification
        case .polaris: return supportsPolarisStatusSync
        case .aurora: return machines.contains { $0.caseInsensitiveCompare("Aurora") == .orderedSame }
        case .selection: return false
        }
    }

    private var hasPerlmutter: Bool {
        machines.contains { $0.caseInsensitiveCompare("Perlmutter") == .orderedSame }
    }
}

struct ProjectPool: Decodable, Equatable, Identifiable {
    let uid: String
    let name: String
    let goal: String?
    let machines: [String]?
    let memberUids: [String]
    let reviewVersion: String
    let crashedCount: Int?
    let failedCount: Int?
    let summary: PoolSummary

    var id: String { uid }
    var allFailed: Bool { !memberUids.isEmpty && failedCount == memberUids.count }

    var failureLabel: String? {
        guard let failedCount, failedCount > 0 else { return nil }
        if crashedCount == memberUids.count { return "Crashed" }
        if allFailed { return "Failed" }
        return "\(failedCount.formatted()) failed"
    }
}

struct SimulationBadge: Decodable, Equatable {
    let state: String
    var title: String?
}

struct PoolSummary: Decodable, Equatable {
    let recordedStatus: String
    let derivedStatus: String?
    let title: String?
    let counts: [String: Int]
    let staleCount: Int
    let dismissedCount: Int
    let total: Int
    let machines: [String]
    let codes: [String]

    var badge: SimulationBadge? {
        derivedStatus.map { SimulationBadge(state: $0, title: title) }
    }

    // The snapshot summarizes one project. Only a union of selected projects
    // can add members. Combine their badges once per UID, before display filters.
    func covering(_ members: [ProjectSimulation]) -> Self {
        guard members.count > total, let first = members.first?.badge else { return self }
        let merged: SimulationBadge
        if members.contains(where: { $0.badge.state == "running" }) {
            merged = SimulationBadge(state: "running")
        } else {
            merged = members.dropFirst().allSatisfy { $0.badge == first } ? first : SimulationBadge(state: "mixed")
        }
        return Self(recordedStatus: recordedStatus, derivedStatus: merged.state, title: merged.title,
                    counts: Dictionary(grouping: members, by: \.status).mapValues(\.count),
                    staleCount: members.filter { $0.staleActivity == true }.count,
                    dismissedCount: members.filter { $0.disposition != nil }.count,
                    total: members.count, machines: Set(members.compactMap(\.machineID)).sorted(),
                    codes: Set(members.compactMap(\.kind)).sorted())
    }
}

struct ProjectSimulation: Decodable, Equatable, Identifiable {
    let uid: String
    let name: String
    let kind: String?
    let status: String
    let state: String
    let disposition: String?
    let staleActivity: Bool?
    let reviewVersion: String?
    let canDismiss: Bool?
    let canReopen: Bool?
    let reviewNote: String?
    let poolGoal: String?
    let machines: [String]?
    let updatedAt: String?
    let details: ProjectSimulationDetails?
    let badge: SimulationBadge

    var id: String { uid }
    var isFinished: Bool { state == "completed" && disposition == nil }
    var machineID: String? {
        guard let host = details?.machineId ?? details?.machine, !host.isEmpty else { return nil }
        return host.lowercased()
    }
    var machineName: String? { machineID == "laptop" ? "Laptop" : details?.machine }
    var remoteMachine: String? { machineID == "laptop" ? nil : machineID }
    var awaitsRemoteCheck: Bool {
        state == "running" || state == "pending" || status.lowercased() == "prepared"
    }
    var needsReview: Bool { state == "attention" || staleActivity == true }
    // A check or catalog edit alone must never move a run or its pool up the feed.
    var sortDate: String? { details?.activityAt }

    var reviewDecision: String? {
        switch disposition {
        case "accepted_failure": "Accepted failure"
        case "put_aside": "Put aside"
        default: nil
        }
    }
}

private enum ProjectSimulationRow: Identifiable {
    case pool(ProjectPool, members: [ProjectSimulation], matching: [ProjectSimulation])
    case poolRecord(ProjectSimulation)
    case simulation(ProjectSimulation)

    var id: String {
        switch self {
        case .pool(let pool, _, _): pool.uid
        case .poolRecord(let record), .simulation(let record): record.uid
        }
    }

    var name: String {
        switch self {
        case .pool(let pool, _, _): pool.name
        case .poolRecord(let record), .simulation(let record): record.name
        }
    }

    var sortDate: String? {
        switch self {
        case .pool(_, _, let matching): matching.compactMap(\.sortDate).max()
        case .poolRecord(let record), .simulation(let record): record.sortDate
        }
    }
}

struct RecordedAttempt: Decodable, Equatable {
    let status: String
    let observedAt: String
    let attemptId: String?
    let jobId: String?
    let startedAt: String?
    let finishedAt: String?
    let checkpointPath: String?
    let savedStep: Int?
    let completedStep: Int?
    let stopReason: String?
    let exitCode: Int?
}

struct ProjectSimulationDetails: Decodable, Equatable {
    let attempts: [RecordedAttempt]?
    let machine: String?
    let machineId: String?
    let runPath: String?
    let updatedAt: String?
    let activityAt: String?
    let activitySource: String?
    let activityEstimated: Bool?
    let observedAt: String?
    let jobId: String?
    let dependentJobIds: [String]?
    let scientificStatus: String?
    let archivePath: String?
    let archiveStatus: String?
    let archiveState: String?
    let files: [ProjectSimulationFile]?
    let fileCount: Int?
    let relatedUids: [String]?
}

struct ProjectCatalogObject: Decodable, Equatable, Identifiable {
    let uid: String
    let name: String
    let kind: String
    let category: String
    let status: String?
    let path: String?
    let recordedAt: String?
    let files: [ProjectSimulationFile]

    var id: String { uid }
}

struct ProjectSimulationFile: Decodable, Equatable, Identifiable {
    let id: String
    let kind: String
    let path: String
}

struct MachineSnapshot: Decodable, Equatable, Identifiable {
    let id: String
    let name: String
    let remoteRuns: Int
    let archiveRecords: Int
    let archivedRuns: Int
    let knownArchiveBytes: Int64?
    let measuredArchives: Int?
    let knownBytes: Int64?
    let measuredRuns: Int
    let quotaUsedBytes: Int64?
    let quotaLimitBytes: Int64?
    var updatedAt: String?
    let storageScope: String?
    let storage: [StorageRecord]?
}

struct StorageRecord: Decodable, Equatable, Identifiable {
    let id: String
    let name: String
    let path: String
    let kind: String
    let sizeBytes: Int64?
    let observedAt: String?
    let archivePath: String?
    let note: String?
    let archiveStatus: String?
    let archiveState: String?
    let archiveDetail: String?
    let archivePlanEligible: Bool?
    let archiveSourceKind: String?
    var isSimulationArchive: Bool { kind == "archive" && archiveSourceKind == "simulation" }

    var archiveKindLabel: String? {
        switch archiveSourceKind {
        case "pool": "Pool"
        case "collection": "Collection"
        case "simulation_history_directory": "History directory"
        default: nil
        }
    }
}

struct SnapshotAlert: Decodable, Equatable, Identifiable {
    let id: String
    let title: String
    let detail: String
    let projectUid: String?
}

private struct ProjectDoctor: View {
    let uid: String
    let store: StatusSyncStore
    @DashboardState private var report: DoctorReport?
    @DashboardState private var checking = false
    @DashboardState private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Button("Check DLite") {
                    checking = true
                    failed = false
                    report = nil
                    Task {
                        defer { checking = false }
                        do { report = try await store.checkDLite(uid) }
                        catch { failed = true }
                    }
                }
                .disabled(checking)
                .help("Check this Mac’s DLite installation and the selected project without contacting a remote site.")
                if checking {
                    ProgressView("Checking local records…").controlSize(.small)
                } else if let report {
                    Text(report.state == "ok" ? "Local checks complete" : "Review local checks")
                    Spacer()
                    Button("Copy report") {
                        let text = report.checks.map { check in
                            [check.message, check.action].filter { !$0.isEmpty }.joined(separator: " ")
                        }.joined(separator: "\n")
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(text, forType: .string)
                    }
                    .help("Copy the redacted checks and suggested actions for review.")
                }
            }
            .controlSize(.small)
            if failed {
                Text("DLite couldn’t run the local checks. Ask your assistant to verify the DLite and Python installation.")
                    .foregroundStyle(.orange)
            }
            if let report {
                ForEach(report.checks, id: \.key) { check in
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Image(systemName: check.state == "ok" ? "checkmark.circle" :
                                check.state == "attention" ? "exclamationmark.triangle" : "questionmark.circle")
                            .foregroundStyle(check.state == "attention" ? Color.orange : Color.secondary)
                            .accessibilityLabel(check.state)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(check.message)
                            if !check.action.isEmpty { Text(check.action).foregroundStyle(.secondary) }
                        }
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
    }
}

struct Dashboard: View {
    static let defaultSize = NSSize(width: 468, height: 564)
    private static let simulationRowHeight: CGFloat = 38

    let snapshot: Snapshot?
    let error: String?
    let isRefreshing: Bool
    let isDemo: Bool
    let lastChecked: Date?
    let hasChanges: Bool
    let newCompletions: Set<SimulationKey>
    let onAcknowledgeCompletion: (SimulationKey) -> Void
    let onAcknowledgeCompletions: () -> Void
    let onRefresh: () -> Void
    let onHide: () -> Void
    let onRestart: () -> Void
    @ObservedObject var archiveQueue: ArchiveQueue
    let archiveQueueReadError: String?
    @ObservedObject var remoteQuotas: RemoteQuotaStore
    @ObservedObject var statusSync: StatusSyncStore
    let presentation: Int
    let resizePanel: ((CGFloat) -> Void)?

    @DashboardState private var tab: Tab = .projects
    @AppStorage(RecordSortOrder.preferenceKey) private var recordSort: RecordSortOrder = .newestFirst
    @DashboardState private var byJob = false
    @DashboardState private var jobFilter = JobFilter.all
    @DashboardState private var jobWindow = JobWindow.week
    @DashboardState private var expandedJob: String?
    @DashboardState private var focus: ListFocus?
    private enum ListFocus: Hashable {
        case job(String)
        case entry(SimulationFeedRow.ID)
    }
    @DashboardState private var feedFilter: FeedFilter = .all
    @DashboardState private var feedFilters = SimulationFeedFilters()
    @DashboardState private var showingProjectFilter = false
    @DashboardState private var showingMachineFilter = false
    @DashboardState private var showingAdvancedFilters = false
    @DashboardState private var simulationKind: String?
    @DashboardState private var simulationFilter: SimulationFilter = .all
    @DashboardState private var expandedSimulation: SimulationKey?
    @DashboardState private var expandedPool: String?
    @DashboardState private var expandedFeedPool: SimulationKey?
    @DashboardState private var reviewingPool: String?
    @DashboardState private var reviewingSimulation: String?
    @DashboardState private var reviewNote = ""
    @DashboardState private var detail: Detail?
    @DashboardState private var storageFilter: StorageFilter = .remote
    @DashboardState private var expandedMachines: Set<String> = []
    @DashboardState private var expandedArchives: Set<String> = []
    @DashboardState private var archiveActionError: String?
    @DashboardState private var archiveExportMessage: String?
    @DashboardState private var resizePointerY: CGFloat?
    @Environment(\.colorScheme) private var scheme

    private enum Tab: String, CaseIterable {
        case projects = "Projects", simulations = "Simulations", storage = "Storage"
    }
    private struct SimulationSelection {
        let scheduler: SchedulerSelection
        let feed: [SimulationEntry]
        let matching: [SimulationEntry]
        let targets: [StatusSyncTarget]
    }
    private struct ProjectSimulationSelection {
        let jobs: [SimulationKey: [SchedulerJob]]
        let types: [String]
        let selectedKind: String?
        let matching: [ProjectSimulation]
        let targets: [StatusSyncTarget]
    }
    private enum Detail: Hashable {
        case project(String), projectObjects(String, String), machine(String), archiveQueue, remoteSync, folderReview
    }
    private enum FeedFilter: String, CaseIterable {
        case all = "All", running = "Running", pending = "Pending", finished = "Finished", attention = "Warning"

        func includes(_ simulation: ProjectSimulation) -> Bool {
            switch self {
            case .all: true
            case .running: simulation.state == "running"
            case .pending: simulation.state == "pending"
            case .finished: simulation.isFinished
            case .attention: simulation.needsReview
            }
        }
    }
    private enum SimulationFilter: String, CaseIterable {
        case all = "All statuses", review = "Needs review", active = "Active"
        case successful = "Successful", dismissed = "Dismissed", other = "Other recorded"

        func includes(_ simulation: ProjectSimulation) -> Bool {
            switch self {
            case .all: true
            case .review: simulation.needsReview
            case .active: simulation.state == "running" || simulation.state == "pending"
            case .successful: simulation.state == "completed" && simulation.disposition == nil
            case .dismissed: simulation.disposition != nil
            case .other: simulation.state == "other"
            }
        }
    }
    private enum StorageFilter: String, CaseIterable {
        case remote, archive, disk

        var title: String {
            switch self {
            case .remote: "Remote runs"
            case .archive: "Archives"
            case .disk: "Measurements"
            }
        }
    }
    private enum ArchiveBadge: String, CaseIterable {
        case unarchived, queued, archived, review

        var title: String {
            switch self {
            case .unarchived: "Unarchived"
            case .queued: "To be archived"
            case .archived: "Archived"
            case .review: "Archive needs review"
            }
        }

        var symbol: String {
            switch self {
            case .unarchived: "circle.dashed"
            case .queued: "flag.fill"
            case .archived: "checkmark.circle.fill"
            case .review: "clock.arrow.circlepath"
            }
        }
    }

    private var accent: Color {
        scheme == .dark ? Color(red: 0.44, green: 0.83, blue: 0.72) :
            Color(red: 0.08, green: 0.39, blue: 0.33)
    }
    private var amber: Color {
        scheme == .dark ? Color(red: 1, green: 0.77, blue: 0.36) :
            Color(red: 0.56, green: 0.32, blue: 0.05)
    }
    private var attentionFill: Color { amber.opacity(0.08) }
    private var blue: Color {
        scheme == .dark ? Color(red: 0.53, green: 0.74, blue: 0.98) :
            Color(red: 0.21, green: 0.34, blue: 0.58)
    }

    var body: some View {
        let selection = tab == .simulations ? snapshot.map(filteredSimulations) : nil
        let projectSelection = visibleProjectSimulations
        VStack(spacing: 0) {
            header(targets: projectSelection?.targets ?? selection?.targets ?? [])
            if !isDemo { JobTrackingBanner(store: statusSync.jobTracking) }
            if let error = statusSync.reviewError {
                Label(error, systemImage: "exclamationmark.circle")
                    .font(.caption)
                    .foregroundStyle(amber)
                    .padding(.horizontal, 20)
                    .padding(.bottom, 8)
            }
            if let snapshot {
                if error != nil {
                    Label("Refresh failed. Showing the previous snapshot.", systemImage: "exclamationmark.circle")
                        .font(.caption)
                        .foregroundStyle(amber)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 20)
                        .padding(.bottom, 8)
                        .help(error ?? "")
                }
                if detail == nil {
                    HStack(spacing: 10) {
                        Picker("View", selection: $tab) {
                            ForEach(Tab.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                        }
                        .pickerStyle(.segmented)
                        .labelsHidden()
                        .controlSize(.large)
                        if tab != .simulations || !byJob { RecordSortButtons(order: $recordSort) }
                    }
                    .padding(.horizontal, 20)
                    .padding(.bottom, 8)
                }
                if detail == nil, let selection, snapshot.jobSources != nil {
                    schedulerToolbar(selection.scheduler)
                        .padding(.horizontal, 20)
                        .padding(.bottom, 4)
                }
                if let batch = statusSync.batch, tab == .simulations || isProjectBatch(batch) {
                    remoteSyncSummary(batch)
                }
                if let detail {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 15) {
                            Button {
                                if case .projectObjects(let uid, _) = detail {
                                    self.detail = .project(uid)
                                } else {
                                    self.detail = nil
                                }
                            } label: {
                                Label(detailBackLabel(detail), systemImage: "chevron.left")
                            }
                            .buttonStyle(.plain)
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(accent)
                            detailContent(detail, in: snapshot, projectSelection: projectSelection)
                        }
                        .padding(.horizontal, 20)
                        .padding(.vertical, 12)
                    }
                    .id(detail)
                } else {
                    ScrollViewReader { reader in
                        ScrollView {
                            VStack(alignment: .leading, spacing: 15) {
                                switch tab {
                                case .projects: projectsView(snapshot)
                                case .simulations:
                                    if let selection { simulationsView(snapshot, selection: selection) }
                                case .storage: storageView(snapshot)
                                }
                            }
                            .padding(.horizontal, 20)
                            .padding(.top, 5)
                            .padding(.bottom, 14)
                        }
                        .id(tab)
                        .task(id: focus) {
                            guard let target = focus else { return }
                            await Task.yield()
                            guard !Task.isCancelled else { return }
                            switch target {
                            case .job(let key): reader.scrollTo(key, anchor: .top)
                            case .entry(let key): reader.scrollTo(key, anchor: .top)
                            }
                            focus = nil
                        }
                    }
                }
            } else {
                VStack(spacing: 9) {
                    if let error {
                        Image(systemName: "exclamationmark.circle")
                            .font(.title)
                            .foregroundStyle(amber)
                        Text("Couldn’t load projects").font(.headline)
                        Text(error).font(.callout).foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                            .textSelection(.enabled)
                        Button("Try again", action: onRefresh)
                            .disabled(isRefreshing)
                    } else {
                        ProgressView().controlSize(.small)
                        Text("Reading project records…").font(.callout).foregroundStyle(.secondary)
                    }
                }
                .padding(24)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            footer
        }
        .frame(width: Self.defaultSize.width)
        .frame(minHeight: resizePanel == nil ? Self.defaultSize.height : nil, maxHeight: .infinity)
        .tint(accent)
        .onChange(of: presentation) { _, _ in
            if !isDemo { statusSync.refreshFolderBadge() }
            if !newCompletions.isEmpty {
                tab = .simulations
                detail = nil
                byJob = false
                jobFilter = .all
                feedFilter = .all
            }
            expandedJob = nil
            expandedSimulation = nil
            expandedPool = nil
            expandedFeedPool = nil
            reviewingPool = nil
            reviewingSimulation = nil
            expandedMachines.removeAll()
            expandedArchives.removeAll()
            resizePointerY = nil
        }
        .alert("Archive queue", isPresented: Binding(
            get: { archiveActionError != nil },
            set: { if !$0 { archiveActionError = nil } }
        )) {
            Button("OK", role: .cancel) { archiveActionError = nil }
        } message: {
            Text(archiveActionError ?? "")
        }
    }

    private var simulationProjectUID: String? {
        if case .projectObjects(let uid, "Simulations") = detail { return uid }
        return nil
    }

    private func isProjectBatch(_ batch: StatusSyncBatch) -> Bool {
        guard let uid = simulationProjectUID else { return false }
        return batch.targets.allSatisfy { $0.projectUID == uid && $0.selection != nil }
    }

    private func header(targets: [StatusSyncTarget]) -> some View {
        let checkSimulations = (tab == .simulations || simulationProjectUID != nil) && !isDemo
        let checkJobs = checkSimulations && byJob && detail == nil
        let refreshLabel = checkJobs ? "Read jobs on the selected machines" : checkSimulations ? selectionHelp(targets) :
            (isDemo ? "Refresh local records" : "Refresh local records and remote quotas")
        return HStack(spacing: 11) {
            ZStack {
                RoundedRectangle(cornerRadius: 11)
                    .fill(accent.opacity(0.13))
                    .frame(width: 41, height: 41)
                if let dliteMark {
                    Image(nsImage: dliteMark)
                        .renderingMode(.template)
                        .resizable()
                        .scaledToFit()
                        .frame(width: 26, height: 24)
                        .foregroundStyle(accent)
                }
            }
            .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text("DLite")
                    .font(.system(size: 21, weight: .semibold))
                HStack(spacing: 10) {
                    Text(databaseSummary)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .help("Combined file size of registered project databases and their SQLite companion files. Shared databases are counted once.")
                    if !isDemo {
                        AgentUsageButton(enabled: error == nil ? snapshot?.agentUsageEnabled : nil,
                                         refreshing: isRefreshing, store: statusSync).fixedSize()
                    }
                }
                .font(.system(size: 11))
            }
            Spacer()
            if isRefreshing || (checkSimulations && (statusSync.batch?.isRunning == true || statusSync.isRefreshingJobs)) {
                ProgressView()
                    .controlSize(.small)
                    .frame(width: 30, height: 30)
                    .accessibilityLabel("Refreshing")
            } else if detail != .folderReview {
                Button {
                    if checkJobs {
                        statusSync.refreshJobs(jobMachines)
                    } else if checkSimulations {
                        statusSync.refreshAll(targets)
                    } else {
                        onRefresh()
                    }
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 15, weight: .medium))
                        .frame(width: 30, height: 30)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.borderless)
                .disabled(checkJobs ? (jobMachines.isEmpty || jobsBusy) : (checkSimulations && selectionDisabled(targets)))
                .help(refreshLabel)
                .accessibilityLabel(refreshLabel)
                .keyboardShortcut("r", modifiers: .command)
            }
        }
        .padding(.horizontal, 20)
        .padding(.top, 17)
        .padding(.bottom, 14)
    }

    private var databaseSummary: String {
        guard let snapshot else { return isDemo ? "Example project data" : "Local project records" }
        guard let size = snapshot.databaseBytes else { return "Project DB size unavailable" }
        let label = isDemo ? "Example project DBs" : "Project DBs"
        let partial = snapshot.projects.contains { $0.databaseBytes == nil }
        return "\(label) · \(partial ? "at least " : "")\(bytes(size))"
    }

    private func selectionDisabled(_ targets: [StatusSyncTarget]) -> Bool {
        targets.isEmpty || jobsBusy || statusSync.isSavingReview
    }

    private func selectionHelp(_ targets: [StatusSyncTarget]) -> String {
        let count = targets.reduce(0) { $0 + ($1.selection?.runUids.count ?? 0) }
        if targets.isEmpty { return "No matching simulations or prepared jobs have a recorded remote machine." }
        if count == 0 { return "Sync prepared jobs for the selected projects and sites." }
        let matches = count == 1 ? "1 matching simulation" : "\(count.formatted()) matching simulations"
        return "Sync the site and pool databases for \(matches). Refresh skips folder searches."
    }

    private func remoteSyncButton(_ targets: [StatusSyncTarget]) -> some View {
        return Button {
            statusSync.refreshAll(targets)
        } label: {
            Label("Check now", systemImage: "arrow.clockwise")
        }
        .buttonStyle(.bordered)
        .disabled(selectionDisabled(targets))
        .help(selectionHelp(targets))
    }

    private func remoteSyncSummary(_ batch: StatusSyncBatch) -> some View {
        let changes = batch.results.values.reduce(0) { $0 + ($1.applied ?? 0) }
        return HStack(spacing: 7) {
            if batch.isRunning {
                ProgressView().controlSize(.small).accessibilityHidden(true)
                Text("Syncing remote status (\(batch.completed) of \(batch.targets.count) checks)")
            } else {
                Text("Remote sync finished · \(changes) status changes")
            }
            Spacer(minLength: 4)
            if detail != .remoteSync {
                Button("Details") { detail = .remoteSync }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Remote sync details")
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
        .padding(.horizontal, 20)
        .padding(.bottom, 8)
    }

    private var footer: some View {
        VStack(spacing: 0) {
            Divider()
            HStack(spacing: 6) {
                if hasChanges {
                    Circle().fill(blue).frame(width: 6, height: 6)
                        .accessibilityHidden(true)
                    Text("New changes").foregroundStyle(blue)
                    Text("·").accessibilityHidden(true)
                }
                if let lastChecked {
                    Text("Local check \(lastChecked.formatted(date: .omitted, time: .shortened))")
                        .help(lastChecked.formatted(date: .complete, time: .standard))
                }
                Spacer()
                if let snapshot, !isDemo {
                    Text(snapshot.hpcStatus == "cached" ? "Recorded HPC status" : "HPC unchecked")
                        .help("Project activity comes from DLite records. This app checks the local registry.")
                    Text("·").accessibilityHidden(true)
                }
                Button("Restart", action: onRestart)
                    .buttonStyle(.borderless)
                    .help("Quit and reopen DLite")
                Button("Hide", action: onHide)
                    .buttonStyle(.borderless)
                    .help("Hide the panel and keep DLite running")
            }
            .font(.system(size: 11))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 20)
            .frame(height: 35)
            if let resizePanel {
                Capsule()
                    .fill(Color.secondary.opacity(0.6))
                    .frame(width: 32, height: 4)
                    .frame(maxWidth: .infinity)
                    .frame(height: 15)
                    .contentShape(Rectangle())
                    .gesture(DragGesture(minimumDistance: 0)
                        .onChanged { _ in
                            // The grip moves as the popover grows. Use screen coordinates.
                            let pointerY = NSEvent.mouseLocation.y
                            let previousY = resizePointerY
                            resizePointerY = pointerY
                            if let previousY { resizePanel(previousY - pointerY) }
                        }
                        .onEnded { _ in resizePointerY = nil })
                    .help("Drag to change the panel height")
                    .accessibilityLabel("Panel height")
                    .accessibilityAdjustableAction { direction in
                        switch direction {
                        case .increment: resizePanel(48)
                        case .decrement: resizePanel(-48)
                        @unknown default: break
                        }
                    }
            }
        }
    }

    private func projectsView(_ snapshot: Snapshot) -> some View {
        let projects = recordSort.sorted(snapshot.projects, name: \.name, date: \.updatedAt)
        return LazyVStack(alignment: .leading, spacing: 0) {
            if projects.isEmpty {
                Text("No DLite projects are registered.")
                    .font(.callout).foregroundStyle(.secondary).padding(12)
                ForEach(snapshot.alerts) { alertRow($0) }
            }
            ForEach(projects) { project in
                if project.id != projects.first?.id { rowDivider }
                let labels = [project.isPrivate == true ? "Private" : nil,
                              project.state == "unavailable" ? "Unavailable" : nil].compactMap { $0 }
                Button {
                    detail = .project(project.uid)
                    expandedSimulation = nil
                    expandedPool = nil
                    simulationFilter = .all
                    simulationKind = nil
                } label: {
                    catalogRow(project.name, icon: project.projectIcon,
                               trailing: labels.isEmpty ? nil : labels.joined(separator: " · "))
                }
                .buttonStyle(.plain)
                .accessibilityLabel(([project.name, project.isDatamakDatabase == true ? "Datamak database" : nil]
                    .compactMap { $0 } + labels).joined(separator: ", "))
            }
        }
        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
    }

    private func projectCatalog(_ project: ProjectSnapshot, in snapshot: Snapshot) -> some View {
        let catalog = Dictionary(grouping: project.catalog ?? [], by: \.category)
        let categories = ["Figures", "Analyses", "Slides & presentations", "Papers & documents",
                          "Emails", "Inputs", "Datasets & restarts", "Pools", "Code development", "Other records"]
        let simulationCount = (project.simulations ?? []).count
        return VStack(alignment: .leading, spacing: 11) {
            Text(project.name).font(.title2.weight(.semibold))
            if let message = project.message {
                Text(message).font(.callout).foregroundStyle(.secondary)
            }
            if project.state != "unavailable" {
                VStack(spacing: 0) {
                    Button {
                        detail = .projectObjects(project.uid, "Simulations")
                    } label: {
                        catalogRow("Simulations", icon: Image(systemName: "waveform"), trailing: simulationCount.formatted())
                    }
                    .buttonStyle(.plain)
                    ForEach(categories, id: \.self) { category in
                        if let objects = catalog[category] {
                            rowDivider
                            Button {
                                detail = .projectObjects(project.uid, category)
                            } label: {
                                catalogRow(category, icon: Image(systemName: catalogIcon(category)), trailing: objects.count.formatted())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
            }
            DisclosureGroup("Project details") {
                VStack(alignment: .leading, spacing: 8) {
                    if !isDemo {
                        ProjectDoctor(uid: project.uid, store: statusSync)
                            .id(project.simulationKey(project.uid))
                    }
                    if let date = displayDate(project.updatedAt) { detailLine("Last record update", date) }
                    if let size = project.databaseBytes {
                        detailLine(project.databaseShared == true ? "Shared database size" : "Database size", bytes(size))
                    }
                    if let path = project.databasePath { pathLine("Project database", path) }
                    if let path = project.profilePath { pathLine("Project profile", path) }
                    ForEach(snapshot.alerts.filter { $0.projectUid == project.uid }) { alertRow($0) }
                    if !isDemo { projectCheckMenu(project) }
                    ForEach(StatusSyncSource.allCases, id: \.self) { source in
                        if let result = statusSync.results[project.uid]?[source] {
                            statusSyncResult(result, projectUID: project.uid, source: source,
                                             canConnect: !statusCheckRunning(project))
                        }
                    }
                }
                .padding(.top, 6)
            }
            .font(.caption)
        }
    }

    private func catalogRow(_ title: String, icon: Image, trailing: String?) -> some View {
        HStack(spacing: 9) {
            icon.foregroundStyle(accent).frame(width: 24).accessibilityHidden(true)
            Text(title).font(.system(size: 13, weight: .medium)).lineLimit(2)
            Spacer(minLength: 6)
            if let trailing { Text(trailing).font(.caption).monospacedDigit().foregroundStyle(.secondary) }
            projectChevron(false)
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 10)
        .contentShape(Rectangle())
    }

    private func catalogIcon(_ category: String) -> String {
        switch category {
        case "Figures": "chart.xyaxis.line"
        case "Slides & presentations": "rectangle.on.rectangle"
        case "Papers & documents": "doc.richtext"
        case "Emails": "envelope"
        case "Analyses": "chart.bar.xaxis"
        case "Datasets & restarts": "cylinder"
        case "Pools": "square.grid.2x2"
        case "Code development": "chevron.left.forwardslash.chevron.right"
        default: "doc"
        }
    }

    private var jobMachines: [String] {
        (snapshot?.jobSources ?? []).map(\.machine).filter { feedFilters.machines?.contains($0) ?? true }
    }

    private var jobsBusy: Bool {
        statusSync.isRefreshingJobs || statusSync.batch?.isRunning == true || !statusSync.operations.isEmpty
    }

    private func jobCounters(_ jobs: [SchedulerJob]) -> some View {
        let counts = JobFilter.allCases.map { (filter: $0, count: jobs.filter($0.includes).count) }
            .filter { $0.filter != .other || $0.count > 0 || jobFilter == .other }
        func toggle(_ filter: JobFilter) {
            jobFilter = jobFilter == filter ? .all : filter
            feedFilter = .all
        }
        return ViewThatFits(in: .horizontal) {
            HStack(spacing: 1) {
                ForEach(counts, id: \.filter) { item in
                    let filter = item.filter
                    let label = "\(filter.rawValue) \(item.count.formatted())"
                    Button { toggle(filter) } label: {
                        HStack(spacing: 2) {
                            if let symbol = filter.symbol {
                                Image(systemName: symbol).font(.system(size: 9, weight: .semibold))
                            } else {
                                Text(filter.rawValue)
                            }
                            Text(item.count.formatted()).bold().monospacedDigit()
                        }
                        .foregroundStyle(jobColor(filter.rawValue))
                        .padding(.horizontal, 3)
                        .frame(minHeight: 20)
                        .background(jobFilter == filter ? Color.primary.opacity(0.10) : .clear,
                                    in: RoundedRectangle(cornerRadius: 5))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(label)
                    .accessibilityAddTraits(jobFilter == filter ? .isSelected : [])
                    .help(filter == .other ? "\(label) (unknown, suspended and finishing)" : label)
                }
            }
            .font(.caption)
            .fixedSize()

            // Keep all filters reachable when wide counts would crowd the toolbar.
            Menu {
                ForEach(counts, id: \.filter) { item in
                    Button("\(item.filter.rawValue) \(item.count.formatted())") { toggle(item.filter) }
                }
            } label: {
                let count = counts.first { $0.filter == jobFilter }?.count ?? 0
                Text("\(jobFilter.rawValue) \(count.formatted())")
            }
            .help(counts.map { "\($0.filter.rawValue) \($0.count.formatted())" }.joined(separator: " · "))
        }
        .frame(maxWidth: .infinity)
    }

    private func schedulerToolbar(_ selection: SchedulerSelection) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 5) {
                Picker("Group simulations", selection: $byJob) {
                    Text("By project").tag(false)
                    Text("By job").tag(true)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 128)
                jobCounters(selection.jobs)
                Picker("Ended jobs", selection: $jobWindow) {
                    ForEach(JobWindow.allCases, id: \.self) { Text($0.title).tag($0) }
                }
                .labelsHidden()
                .fixedSize()
                .help("History for ended jobs. Jobs still in the queue are always included.")
                if !isDemo {
                    Button {
                        statusSync.refreshJobs(jobMachines)
                    } label: {
                        Label("Check jobs", systemImage: "arrow.clockwise")
                    }
                    .labelStyle(.iconOnly)
                    .fixedSize()
                    .disabled(jobMachines.isEmpty || jobsBusy)
                    .help("Check jobs for the signed-in account on the selected machines.")
                }
            }
            .controlSize(.small)
            if statusSync.isRefreshingJobs {
                HStack {
                    ProgressView().controlSize(.small)
                    Text("Checking scheduler jobs…").font(.caption)
                }
            } else if let message = statusSync.jobRefreshMessage, !message.isEmpty {
                Text(message).font(.caption).foregroundStyle(amber).lineLimit(2).help(message)
            } else if !byJob && !selection.sources.isEmpty && selection.sources.allSatisfy({ $0.checkedAt == nil }) {
                Text("Click the refresh arrow beside the time range to check jobs.").font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func jobColor(_ status: String) -> Color {
        switch status {
        case "Running", "Finishing": accent
        case "Pending": blue
        case "Held", "Suspended", "Terminated": amber
        case "Failed": .red
        case "Jobs": .primary
        default: .secondary
        }
    }

    private func jobBadge(_ jobs: [SchedulerJob], pool: SimulationBadge? = nil) -> some View {
        let label = jobs.first?.label ?? "Unknown"
        let more = Dictionary(grouping: jobs.dropFirst().filter { !$0.ended }, by: \.label)
        return VStack(alignment: .trailing, spacing: 3) {
            if let pool {
                statusPill(pool.state, title: pool.title)
                    .lineLimit(1).frame(maxWidth: 112, alignment: .trailing)
                    .help("Status across all simulations in this pool, including hidden members")
                if !jobs.isEmpty {
                    Text("Job · \(label)")
                        .font(.caption2.weight(.medium)).foregroundStyle(jobColor(label))
                }
            } else {
                Text(label)
                    .font(.system(size: 10, weight: .medium))
                    .foregroundStyle(jobColor(label))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 3)
                    .background(jobColor(label).opacity(0.1), in: Capsule())
                    .help(jobs.isEmpty ? "No matching scheduler job in this window" : "Scheduler job status")
            }
            ForEach(more.keys.sorted(), id: \.self) { state in
                Text("+\(more[state]?.count ?? 0) \(state.lowercased())")
                    .font(.caption2.weight(.medium)).foregroundStyle(jobColor(state))
            }
        }
        .fixedSize()
    }

    @ViewBuilder
    private func schedulerList(_ selection: SchedulerSelection, snapshot: Snapshot) -> some View {
        let filtered = selection.jobs.filter(jobFilter.includes)
        let bySite = Dictionary(grouping: filtered, by: \.machine)
        if selection.sources.isEmpty {
            Text("No supported machines selected.").font(.caption).foregroundStyle(.secondary)
        }
        ForEach(selection.sources) { source in
            let jobs = bySite[source.machine] ?? []
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Label(source.machine.capitalized, systemImage: "server.rack").font(.callout.weight(.semibold))
                    if let owner = source.owner { Text(owner).foregroundStyle(.secondary) }
                    Spacer()
                    Text(jobCount(jobs)).monospacedDigit()
                }
                .font(.caption)
                let checked = displayDate(source.checkedAt, includeTime: true)
                let warning = !source.complete || source.stale
                let status = checked == nil ? "Unchecked" : !source.complete ? "Incomplete" : source.stale ? "Stale" : "Checked"
                Text([status, checked, source.message].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.caption).foregroundStyle(warning ? amber : .secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if jobs.isEmpty && !warning {
                    Text("No jobs match these filters.").font(.caption).foregroundStyle(.secondary)
                }
                LazyVStack(spacing: 0) {
                    ForEach(jobs) { job in
                        schedulerRow(job, snapshot: snapshot)
                            .overlay(alignment: .top) { if job.id != jobs.first?.id { rowDivider } }
                    }
                }
                .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
            }
        }
    }

    private func jobCount(_ jobs: [SchedulerJob]) -> String {
        let ended = jobs.filter(\.ended).count
        let unknown = jobs.filter { !$0.ended && $0.label == "Unknown" }.count
        let summary = "\(jobs.count - ended - unknown) active · \(ended) ended"
        return unknown == 0 ? summary : "\(summary) · \(unknown) unknown"
    }

    private func jobSummary(_ job: SchedulerJob) -> String {
        let nodes = job.nodes.map { $0 == 1 ? "1 node" : "\($0) nodes" }
        let detail: String?
        if job.ended {
            let end = displayDate(job.endedAt, includeTime: true)
            let code = job.exitCode.map { "Exit \($0)" }
            detail = [end, code].compactMap { $0 }.joined(separator: " · ")
        } else if job.stale {
            detail = "Stale · Last seen \(job.status.lowercased())"
        } else if job.label == "Running" {
            detail = [job.elapsed, job.walltime].compactMap { $0 }.joined(separator: " / ")
        } else if job.label == "Held" {
            detail = job.reason ?? job.dependency ?? job.queue
        } else if let start = displayDate(job.estimatedStart, includeTime: true) {
            detail = "Estimated start \(start)"
        } else {
            detail = job.reason ?? job.queue
        }
        return [nodes, detail].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private func schedulerRow(_ job: SchedulerJob, snapshot: Snapshot) -> some View {
        let expanded = expandedJob == job.id
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedJob = expanded ? nil : job.id
            } label: {
                HStack(spacing: 8) {
                    VStack(alignment: .leading, spacing: 3) {
                        HStack {
                            Text(job.shortID).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                            Text(job.jobName).font(.system(size: 12, weight: .medium)).lineLimit(1)
                        }
                        Text(jobSummary(job)).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                    }
                    Spacer(minLength: 2)
                    jobBadge([job])
                    projectChevron(expanded)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                VStack(alignment: .leading, spacing: 5) {
                    let links = job.links.filter { feedFilters.projects?.contains($0.projectUid) ?? true }
                    if links.isEmpty {
                        Text("No linked project").foregroundStyle(.secondary)
                    }
                    ForEach(links, id: \.self) { link in
                        if let project = snapshot.projects.first(where: { $0.uid == link.projectUid }) {
                            Text(project.name).foregroundStyle(.secondary)
                            Button {
                                showLinkedTarget(link, project: project)
                            } label: {
                                Label(link.targetName, systemImage: link.targetKind == "pool" ? "square.stack.3d.up" : "waveform")
                                    .multilineTextAlignment(.leading)
                            }
                            .buttonStyle(.borderless)
                            .help("Show in project")
                        }
                    }
                    jobDetails(job)
                }
                .font(.caption)
                .padding(.horizontal, 10)
                .padding(.bottom, 8)
            }
        }
    }

    @ViewBuilder
    private func jobDetails(_ job: SchedulerJob) -> some View {
        detailLine("Job", job.jobId)
        if job.stale && !job.ended { detailLine("Last known status", job.status) }
        if let queue = job.queue { detailLine("Queue", queue) }
        if let nodes = job.nodes { detailLine("Nodes", nodes.formatted()) }
        if let elapsed = job.elapsed { detailLine("Elapsed", elapsed) }
        if let limit = job.walltime { detailLine("Wall time", limit) }
        if let reason = job.reason, !reason.isEmpty { detailLine("Reason", reason) }
        if let dependency = job.dependency { detailLine("Dependency", dependency) }
        if let date = displayDate(job.submittedAt, includeTime: true) { detailLine("Submitted", date) }
        if job.startedAt == nil, let date = displayDate(job.estimatedStart, includeTime: true) {
            detailLine("Estimated start", date)
        }
        if let date = displayDate(job.startedAt, includeTime: true) { detailLine("Started", date) }
        if let date = displayDate(job.endedAt, includeTime: true) { detailLine("Ended", date) }
        if let code = job.exitCode { detailLine("Exit code", String(code)) }
        if let date = displayDate(job.checkedAt, includeTime: true) { detailLine("Checked", date) }
    }

    @ViewBuilder
    private func linkedJobs(_ jobs: [SchedulerJob]) -> some View {
        if !jobs.isEmpty {
            VStack(alignment: .leading, spacing: 5) {
                sectionTitle("Scheduler jobs")
                ForEach(jobs) { job in
                    Button {
                        if detail != nil {
                            detail = nil
                            tab = .simulations
                            feedFilters = SimulationFeedFilters()
                            jobWindow = .week
                        }
                        if !jobFilter.includes(job) { jobFilter = .all }
                        byJob = true
                        expandedJob = job.id
                        focus = .job(job.id)
                    } label: {
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text("\(job.machine.capitalized) · \(job.shortID) · \(job.jobName)")
                                    .fontWeight(.medium)
                                Text(jobSummary(job)).foregroundStyle(.secondary)
                            }
                            .multilineTextAlignment(.leading)
                            Spacer()
                            jobBadge([job])
                            Image(systemName: "arrow.up.right")
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help("Show scheduler job")
                }
            }
            .font(.caption)
            .padding(10)
            .background(panelFill, in: RoundedRectangle(cornerRadius: 8))
            .padding(.horizontal, 6)
            .padding(.bottom, 6)
        }
    }


    private func showLinkedTarget(_ link: SchedulerJob.Link, project: ProjectSnapshot) {
        let target = project.simulationKey(link.targetUid)
        byJob = false
        feedFilter = .all
        reviewingPool = nil
        reviewingSimulation = nil
        let groups = project.poolGroups ?? []
        if link.targetKind == "pool", !groups.contains(where: { $0.uid == link.targetUid }) {
            if project.simulationPools?.contains(where: { $0.uid == link.targetUid }) == true {
                simulationFilter = .all
                simulationKind = nil
                expandedPool = link.targetUid
                detail = .projectObjects(project.uid, "Simulations")
            } else {
                detail = .projectObjects(project.uid, "Pools")
            }
            return
        }
        if feedFilters.advancedCount > 0 {
            feedFilters.codes = nil
            feedFilters.useDateRange = false
        }
        expandedSimulation = link.targetKind == "pool" ? nil : target
        if link.targetKind == "pool" {
            expandedFeedPool = target
        } else {
            expandedFeedPool = groups.first { $0.memberUids.contains(link.targetUid) }.map { project.simulationKey($0.uid) }
        }
        focus = .entry(expandedFeedPool.map(SimulationFeedRow.ID.pool) ?? .simulation(target))
    }

    private func filteredSimulations(_ snapshot: Snapshot) -> SimulationSelection {
        let feed = snapshot.simulationFeed
        let scopedFeed = feedFilters.projects.map { snapshot.simulationFeed(in: $0) } ?? feed
        let scheduler = SchedulerSelection(snapshot: snapshot, filters: feedFilters, window: jobWindow, state: jobFilter)
        let matching = scopedFeed.filter {
            if jobFilter != .all && !scheduler.matchingRuns.contains($0.id) { return false }
            let flagged = feedFilter == .attention && workerReport($0.run, in: $0.project) != nil
            return (feedFilter.includes($0.run) || flagged) && feedFilters.includes($0)
        }
        let projects = snapshot.projects.filter { feedFilters.projects?.contains($0.uid) ?? true }
        let targets = StatusSyncTarget.selected(matching, preparedProjects: projects, machines: feedFilters.machines)
        return SimulationSelection(scheduler: scheduler, feed: feed, matching: matching, targets: targets)
    }

    private func simulationsView(_ snapshot: Snapshot, selection: SimulationSelection) -> some View {
        let feed = selection.feed
        let linked = Set((snapshot.schedulerJobs ?? []).flatMap { $0.links.map(\.projectUid) })
        let projects = snapshot.projects.filter {
            !($0.simulations ?? []).isEmpty || !($0.preparedSites ?? []).isEmpty || linked.contains($0.uid)
        }
        let projectChoices = projects.map { ChecklistChoice(id: $0.uid, name: $0.name) }.sorted(by: ChecklistChoice.byName)
        var hosts = Dictionary(feed.map { ($0.machineID, $0.machine) }, uniquingKeysWith: { first, _ in first })
        for project in projects {
            for site in project.preparedSites ?? [] { hosts[site] = site.capitalized }
        }
        for source in snapshot.jobSources ?? [] { hosts[source.machine] = source.machine.capitalized }
        let machines = hosts.map { ChecklistChoice(id: $0.key, name: $0.value) }.sorted(by: ChecklistChoice.byName)
        let projectLabel = feedFilters.projects.map { "Projects (\($0.count.formatted()))" } ?? "Projects"
        let hpcLabel = feedFilters.machines.map { "HPC (\($0.count.formatted()))" } ?? "HPC"
        let advancedLabel = feedFilters.advancedCount == 0 ? "Advanced" : "Advanced (\(feedFilters.advancedCount))"
        return VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 6) {
                if !byJob {
                    Picker("Simulation status", selection: $feedFilter) {
                        ForEach(FeedFilter.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                    }
                    .labelsHidden()
                    .frame(width: 90)
                    .help("Filter by individual simulation status")
                }
                Button { showingProjectFilter.toggle() } label: {
                    Label(projectLabel, systemImage: "folder")
                }
                .help("Filter simulations by project")
                .disabled(projectChoices.isEmpty)
                .popover(isPresented: $showingProjectFilter, arrowEdge: .bottom) {
                    filterChecklist("Projects", options: projectChoices, selected: $feedFilters.projects)
                        .frame(width: 335)
                }
                Button(hpcLabel) { showingMachineFilter.toggle() }
                    .help("Filter simulations by supercomputer")
                    .disabled(machines.isEmpty)
                    .popover(isPresented: $showingMachineFilter, arrowEdge: .bottom) {
                        filterChecklist("Supercomputers", options: machines, selected: $feedFilters.machines)
                            .frame(width: 250)
                    }
                if !byJob {
                    Button { showingAdvancedFilters.toggle() } label: {
                        Label(advancedLabel, systemImage: "line.3.horizontal.decrease")
                    }
                    .help("Filter by code or last simulation activity")
                    .popover(isPresented: $showingAdvancedFilters, arrowEdge: .bottom) {
                        advancedFilters(feed)
                    }
                }
                Spacer(minLength: 0)
                if !isDemo {
                    if !byJob { remoteSyncButton(selection.targets).labelStyle(.iconOnly) }
                    let count = statusSync.folderCatalog?.foldersToReview.count ?? 0
                    Button { detail = .folderReview } label: {
                        Text(count.formatted())
                            .font(.caption.bold().monospacedDigit())
                            .foregroundStyle(scheme == .dark ? Color.black : Color.white)
                            .padding(.horizontal, 6)
                            .frame(minWidth: 22, minHeight: 20)
                            .background(count > 0 ? accent : Color.gray, in: Capsule())
                    }
                    .buttonStyle(.plain)
                    .fixedSize()
                    .help("Review folders across all sites and projects")
                    .accessibilityLabel("Folders to review")
                    .accessibilityValue(count.formatted())
                }
            }
            .controlSize(.small)
            if byJob {
                schedulerList(selection.scheduler, snapshot: snapshot)
            } else {
                simulationFeedList(snapshot, selection: selection)
            }
        }
    }

    private func simulationFeedList(_ snapshot: Snapshot, selection: SimulationSelection) -> some View {
        let feed = selection.feed
        let grouped = snapshot.groupedSimulationFeed(selection.matching, in: feedFilters.projects)
        let rows = recordSort.sorted(grouped, name: \.name, date: \.sortDate)
        let jobs = selection.scheduler.byTarget
        return VStack(alignment: .leading, spacing: 9) {
            if !newCompletions.isEmpty {
                HStack {
                    Button {
                        feedFilters = SimulationFeedFilters()
                        jobFilter = .all
                        feedFilter = .finished
                    } label: {
                        Label("\(newCompletions.count.formatted()) newly finished", systemImage: "checkmark.circle.fill")
                            .foregroundStyle(Color.green)
                    }
                    .buttonStyle(.plain)
                    .help("Show finished simulations from all projects")
                    Spacer()
                    Button("Mark seen", action: onAcknowledgeCompletions).buttonStyle(.borderless)
                }
                .font(.caption)
            }
            if jobFilter != .all {
                let unmatched = selection.scheduler.jobs.filter { jobFilter.includes($0) && $0.links.isEmpty }.count
                if unmatched > 0 {
                    Button {
                        byJob = true
                    } label: {
                        Label(unmatched == 1 ? "1 unlinked job" : "\(unmatched) unlinked jobs", systemImage: "list.bullet")
                    }
                    .font(.caption)
                    .buttonStyle(.borderless)
                    .help("Show all matching scheduler jobs, including jobs with no linked project")
                }
            }
            if rows.isEmpty {
                VStack(alignment: .leading, spacing: 7) {
                    Text(feed.isEmpty ? "No simulations are recorded." : "No simulations match these filters.")
                        .font(.callout).foregroundStyle(.secondary)
                    if !feed.isEmpty {
                        Button("Clear filters") {
                            feedFilters = SimulationFeedFilters()
                            feedFilter = .all
                            jobFilter = .all
                        }
                        .buttonStyle(.borderless)
                    }
                }
                .padding(12)
            } else {
                LazyVStack(spacing: 0) {
                    ForEach(rows) { row in
                        Group {
                            switch row {
                            case .simulation(let entry):
                                simulationItem(entry.run, project: entry.project, inFeed: true, jobs: jobs[entry.id] ?? [])
                            case .pool(let key, let pool, let members, let matching):
                                feedPoolItem(key, pool: pool, members: members, matching: matching,
                                             jobs: jobs[key] ?? [], byTarget: jobs)
                            }
                        }
                        .overlay(alignment: .top) { if row.id != rows.first?.id { rowDivider } }
                    }
                }
                .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
            }
        }
    }

    private func feedPoolItem(_ key: SimulationKey, pool: ProjectPool, members: [ProjectSimulation],
                              matching: [SimulationEntry],
                              jobs: [SchedulerJob], byTarget: [SimulationKey: [SchedulerJob]]) -> some View {
        let expanded = expandedFeedPool == key
        let overview = pool.summary.covering(members)
        let reported = matching.contains { workerReport($0.run, in: $0.project) != nil }
        let newlyFinished = matching.filter { newCompletions.contains($0.id) }.count
        let visible = expanded ? recordSort.sorted(matching, name: \.run.name, date: \.sortDate) : []
        let count = matching.count < members.count
            ? "\(matching.count.formatted()) of \(members.count.formatted()) simulations"
            : members.count == 1 ? "1 simulation" : "\(members.count.formatted()) simulations"
        let projectNames = Set(matching.map { $0.project.name })
        let subtitle = projectNames.count == 1 ? projectNames.first : "\(projectNames.count) projects"
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedFeedPool = expanded ? nil : key
                expandedSimulation = nil
                reviewingSimulation = nil
            } label: {
                poolRow(jobs: jobs, overview: overview, name: pool.name, goal: expanded ? (pool.goal ?? subtitle) : subtitle,
                        machines: pool.machines, summary: newlyFinished > 0 ? "\(count) · \(newlyFinished.formatted()) newly finished" : count,
                        needsReview: members.contains { $0.needsReview }, expanded: expanded,
                        newlyFinished: newlyFinished > 0,
                        failureLabel: overview.total == pool.summary.total ? pool.failureLabel : nil, reported: reported)
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                poolDetails(overview)
                linkedJobs(jobs)
                LazyVStack(spacing: 0) {
                    ForEach(visible) { entry in
                        if entry.id != visible.first?.id { rowDivider }
                        simulationItem(entry.run, project: entry.project, inFeed: true, jobs: byTarget[entry.id] ?? [])
                    }
                }
                .background(poolSimulationFill, in: RoundedRectangle(cornerRadius: 8))
                .padding(.leading, 15)
                .padding(.trailing, 5)
                .padding(.bottom, 5)
            }
        }
    }

    private func filterChecklist(_ title: String, options: [ChecklistChoice],
                                 selected: Binding<Set<String>?>) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            sectionTitle(title)
            FilterChecklist(options: options, selected: selected)
        }
        .padding(12)
    }

    private func advancedFilters(_ feed: [SimulationEntry]) -> some View {
        let codes = Set(feed.map(\.code)).map { ChecklistChoice(id: $0, name: $0) }.sorted(by: ChecklistChoice.byName)
        return ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    sectionTitle("Advanced filters")
                    Spacer()
                    if feedFilters.advancedCount > 0 {
                        Button("Reset") {
                            feedFilters.codes = nil
                            feedFilters.useDateRange = false
                        }
                        .buttonStyle(.borderless)
                    }
                }
                DisclosureGroup("Code · \(feedFilters.codes?.count.formatted() ?? "All")") {
                    FilterChecklist(options: codes, selected: $feedFilters.codes)
                        .padding(.top, 6)
                }
                Divider()
                Toggle("Filter by last simulation activity", isOn: $feedFilters.useDateRange)
                    .toggleStyle(.checkbox)
                if feedFilters.useDateRange {
                    DatePicker("From", selection: $feedFilters.dateFrom, in: ...feedFilters.dateThrough,
                               displayedComponents: .date)
                    DatePicker("Through", selection: $feedFilters.dateThrough, in: feedFilters.dateFrom...,
                               displayedComponents: .date)
                }
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(width: 320, height: 280)
    }

    private var visibleProjectSimulations: ProjectSimulationSelection? {
        guard let uid = simulationProjectUID,
              let project = snapshot?.projects.first(where: { $0.uid == uid }) else { return nil }
        return filteredProjectSimulations(project)
    }

    private func filteredProjectSimulations(_ project: ProjectSnapshot) -> ProjectSimulationSelection {
        let simulations = project.simulations ?? []
        let poolRecords = project.simulationPools ?? []
        let types = Set((simulations + poolRecords).map { $0.kind ?? "Unspecified" }).sorted()
        let selectedKind = simulationKind.flatMap { types.contains($0) ? $0 : nil }
        let matching = simulations.filter {
            (selectedKind == nil || ($0.kind ?? "Unspecified") == selectedKind) &&
                (simulationFilter.includes($0) || (simulationFilter == .review && workerReport($0, in: project) != nil))
        }
        let entries = matching.map { SimulationEntry(id: project.simulationKey($0.uid), project: project, run: $0) }
        var filters = SimulationFeedFilters()
        filters.projects = [project.uid]
        let jobs = snapshot.map { SchedulerSelection(snapshot: $0, filters: filters, window: .week, state: .all).byTarget }
        return ProjectSimulationSelection(jobs: jobs ?? [:], types: types, selectedKind: selectedKind, matching: matching,
                                          targets: StatusSyncTarget.selected(entries, preparedProjects: [project]))
    }

    private func projectSimulations(_ selection: ProjectSimulationSelection, project: ProjectSnapshot) -> some View {
        let simulations = project.simulations ?? []
        let poolRecords = project.simulationPools ?? []
        let types = selection.types
        let selectedKind = selection.selectedKind
        let matching = selection.matching
        let byUID = Dictionary(uniqueKeysWithValues: simulations.map { ($0.uid, $0) })
        let matchingUIDs = Set(matching.map(\.uid))
        let pools = project.poolGroups ?? []
        let pooledUIDs = Set(pools.flatMap(\.memberUids))
        let poolRows: [ProjectSimulationRow] = pools.compactMap { pool in
            let members = pool.memberUids.compactMap { byUID[$0] }
            let visible = members.filter { matchingUIDs.contains($0.uid) }
            return visible.isEmpty ? nil : .pool(pool, members: members, matching: visible)
        }
        let recordRows = poolRecords.filter {
            (selectedKind == nil || ($0.kind ?? "Unspecified") == selectedKind) && simulationFilter.includes($0)
        }.map(ProjectSimulationRow.poolRecord)
        let individualRows = matching.filter { !pooledUIDs.contains($0.uid) }.map(ProjectSimulationRow.simulation)
        let rows = recordSort.sorted(poolRows + recordRows + individualRows, name: \.name, date: \.sortDate)
        return VStack(alignment: .leading, spacing: 7) {
            HStack {
                sectionTitle("Simulations")
                Text(rows.count.formatted()).font(.caption).foregroundStyle(.secondary)
                    .monospacedDigit()
                Spacer(minLength: 4)
                Picker("Simulation status", selection: $simulationFilter) {
                    ForEach(SimulationFilter.allCases, id: \.self) { status in
                        Text(status.rawValue).tag(status)
                    }
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .controlSize(.small)
                .fixedSize()
                if types.count > 1 {
                    Picker("Simulation type", selection: Binding(get: { selectedKind }, set: {
                        simulationKind = $0
                        expandedSimulation = nil
                        reviewingPool = nil
                    })) {
                        Text("All types").tag(nil as String?)
                        ForEach(types, id: \.self) { kind in Text(kind).tag(Optional(kind)) }
                    }
                    .pickerStyle(.menu)
                    .labelsHidden()
                    .controlSize(.small)
                    .fixedSize()
                }
            }
            if rows.isEmpty {
                Text(simulations.isEmpty && poolRecords.isEmpty ? "No simulations recorded." : "No simulations match these filters.")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(rows) { row in
                        Group {
                            switch row {
                            case .pool(let pool, let members, let visible):
                                poolItem(pool, project: project, members: members, matching: visible,
                                         jobs: selection.jobs[project.simulationKey(pool.uid)] ?? [])
                            case .poolRecord(let record):
                                poolRecordItem(record, jobs: selection.jobs[project.simulationKey(record.uid)] ?? [])
                            case .simulation(let simulation):
                                simulationItem(simulation, project: project, jobs: selection.jobs[project.simulationKey(simulation.uid)] ?? [])
                            }
                        }
                        .overlay(alignment: .top) {
                            if row.id != rows.first?.id { rowDivider }
                        }
                    }
                }
                .background(panelFill, in: RoundedRectangle(cornerRadius: 8))
            }
        }
        .onChange(of: simulationFilter) { _, _ in
            expandedSimulation = nil
            reviewingSimulation = nil
            reviewingPool = nil
        }
    }

    private func poolItem(_ pool: ProjectPool, project: ProjectSnapshot,
                          members: [ProjectSimulation], matching: [ProjectSimulation], jobs: [SchedulerJob]) -> some View {
        let expanded = expandedPool == pool.uid
        let eligible = members.filter { $0.canDismiss == true }
        let needsReview = members.filter(\.needsReview).count
        let count = matching.count == members.count
            ? "\(members.count.formatted()) simulations"
            : "\(matching.count.formatted()) of \(members.count.formatted()) simulations"
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedPool = expanded ? nil : pool.uid
                expandedSimulation = nil
                reviewingSimulation = nil
                reviewingPool = nil
            } label: {
                poolRow(jobs: jobs, overview: pool.summary, name: pool.name, goal: pool.goal, machines: pool.machines,
                        summary: needsReview == 0 ? count : "\(count) · \(needsReview.formatted()) to review",
                        needsReview: needsReview > 0, expanded: expanded, failureLabel: pool.failureLabel,
                        reported: matching.contains { workerReport($0, in: project) != nil })
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                rowDivider
                poolDetails(pool.summary)
                linkedJobs(jobs)
                if !isDemo, let database = project.databasePath, !eligible.isEmpty {
                    poolReviewAction(pool, project: project, database: database,
                                     eligible: eligible, total: members.count)
                }
                simulationList(matching, project: project)
                    .background(poolSimulationFill, in: RoundedRectangle(cornerRadius: 8))
                    .padding(.leading, 15)
                    .padding(.trailing, 5)
                    .padding(.bottom, 5)
            }
        }
    }

    private func poolRecordItem(_ pool: ProjectSimulation, jobs: [SchedulerJob]) -> some View {
        let expanded = expandedPool == pool.uid
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedPool = expanded ? nil : pool.uid
                expandedSimulation = nil
                reviewingSimulation = nil
                reviewingPool = nil
            } label: {
                poolRow(jobs: jobs, name: pool.name, goal: pool.poolGoal, machines: pool.machines,
                        summary: "0 linked simulations",
                        needsReview: pool.needsReview, expanded: expanded)
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                rowDivider
                linkedJobs(jobs)
                simulationDetails(pool)
            }
        }
    }

    private func poolDetails(_ summary: PoolSummary) -> some View {
        let labels = summary.counts.sorted { $0.key < $1.key }.map { status, count in
            "\(count.formatted()) \(status.isEmpty ? "Unknown" : status)"
        }
        return VStack(alignment: .leading, spacing: 4) {
            detailLine("Recorded pool status", summary.recordedStatus)
            detailLine(summary.total == 1 ? "1 member" : "All \(summary.total.formatted()) members", labels.joined(separator: " · "))
            detailLine("Review", "\(summary.staleCount.formatted()) stale · \(summary.dismissedCount.formatted()) dismissed")
            if !summary.codes.isEmpty { detailLine("Codes", summary.codes.joined(separator: ", ")) }
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 6)
    }

    private func poolRow(jobs: [SchedulerJob], overview: PoolSummary? = nil,
                         name: String, goal: String?, machines: [String]?, summary: String,
                         needsReview: Bool, expanded: Bool, newlyFinished: Bool = false,
                         failureLabel: String? = nil, reported: Bool = false) -> some View {
        let sites = overview?.machines.map { $0.contains(".") ? $0 : $0.capitalized } ?? []
        let location = (sites.isEmpty ? machines ?? [] : sites).joined(separator: ", ")
        return HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.system(size: 12, weight: .medium)).lineLimit(2)
                Text(goal ?? "Scan goal unrecorded")
                    .font(.caption).foregroundStyle(.secondary)
                    .lineLimit(expanded ? nil : 2)
                Text([location, "Pool", summary].filter { !$0.isEmpty }.joined(separator: " · "))
                    .font(.caption).foregroundStyle(newlyFinished ? .green : (needsReview ? amber : .secondary))
                if let failureLabel {
                    Text("Simulations · \(failureLabel)").font(.caption2).foregroundStyle(.red)
                }
                if reported {
                    Text("Worker activity · Claim unverified").font(.caption2).foregroundStyle(amber)
                }
            }
            .multilineTextAlignment(.leading)
            Spacer(minLength: 4)
            jobBadge(jobs, pool: overview?.badge)
            projectChevron(expanded)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 7)
        .contentShape(Rectangle())
    }

    @ViewBuilder
    private func poolReviewAction(_ pool: ProjectPool, project: ProjectSnapshot, database: String,
                                  eligible: [ProjectSimulation], total: Int) -> some View {
        if reviewingPool == pool.uid {
            let stale = eligible.filter { $0.staleActivity == true }.count
            VStack(alignment: .leading, spacing: 6) {
                Text("Dismiss \(eligible.count.formatted()) of \(total.formatted()) pool simulations in this project, including eligible simulations hidden by filters.")
                    .font(.caption)
                if stale > 0 {
                    Text("\(stale.formatted()) have stale recorded activity.")
                        .font(.caption).foregroundStyle(amber)
                }
                dismissalControls(cancel: { reviewingPool = nil }) { decision in
                    statusSync.dismissPool(projectUID: project.uid, databasePath: database, poolUID: pool.uid,
                                           version: pool.reviewVersion, decision: decision, note: reviewNote)
                    reviewingPool = nil
                }
            }
            .disabled(statusSync.isSavingReview)
            .padding(10)
        } else {
            Button("Dismiss \(eligible.count.formatted()) in pool…") {
                reviewingSimulation = nil
                reviewNote = ""
                reviewingPool = pool.uid
            }
            .disabled(statusSync.isSavingReview)
            .padding(10)
        }
    }

    private func simulationList(_ simulations: [ProjectSimulation], project: ProjectSnapshot) -> some View {
        let visible = recordSort.sorted(simulations, name: \.name, date: \.sortDate)
        return LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(visible) { simulation in
                simulationItem(simulation, project: project)
                    .overlay(alignment: .top) {
                        if simulation.id != visible.first?.id { rowDivider }
                    }
            }
        }
        .background(panelFill, in: RoundedRectangle(cornerRadius: 8))
    }

    private func workerReport(_ run: ProjectSimulation, in project: ProjectSnapshot) -> PoolActivity? {
        guard run.disposition == nil,
              let claim = statusSync.poolReport(project: project.uid, uid: run.uid),
              max(run.details?.observedAt ?? "", run.details?.updatedAt ?? "") < claim.observedAt,
              let checked = try? Date.ISO8601FormatStyle().parse(claim.observedAt),
              Date().timeIntervalSince(checked) < 3600 * 2 else { return nil }
        return claim
    }

    private func simulationItem(_ simulation: ProjectSimulation, project: ProjectSnapshot, inFeed: Bool = false,
                                jobs: [SchedulerJob] = []) -> some View {
        let key = project.simulationKey(simulation.uid)
        let expanded = expandedSimulation == key
        let isNew = inFeed && newCompletions.contains(key)
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedSimulation = expanded ? nil : key
                if !expanded && newCompletions.contains(key) {
                    onAcknowledgeCompletion(key)
                }
                reviewingSimulation = nil
                reviewingPool = nil
            } label: {
                simulationRow(simulation, expanded: expanded, project: inFeed ? project.name : nil, isNew: isNew,
                              report: workerReport(simulation, in: project))
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            .background(isNew ? Color.green.opacity(0.14) : .clear, in: RoundedRectangle(cornerRadius: 8))
            if expanded {
                linkedJobs(jobs)
                if !isDemo, project.databasePath != nil, simulation.machineID != "laptop" {
                    simulationStatusCheck(simulation, project: project, key: key)
                }
                if simulation.details?.relatedUids?.isEmpty == false {
                    relatedCatalog(simulation, in: project)
                    DisclosureGroup("Run details") { simulationDetails(simulation) }
                        .font(.caption)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                } else {
                    simulationDetails(simulation)
                }
                if !isDemo, let database = project.databasePath, let version = simulation.reviewVersion {
                    simulationReviewActions(simulation, project: project, database: database, version: version)
                }
            }
        }
    }

    private func simulationStatusCheck(_ simulation: ProjectSimulation, project: ProjectSnapshot,
                                       key: SimulationKey) -> some View {
        let machine = simulation.remoteMachine
        let check = statusSync.runChecks[project.uid]
        let selected = check?.key == key
        let busy = statusCheckRunning(project) || statusSync.isSavingReview
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Button {
                    if let machine { statusSync.refreshRun(projectUID: project.uid, key: key, machine: machine) }
                } label: {
                    Label("Refresh status", systemImage: "arrow.clockwise")
                }
                .controlSize(.small)
                .disabled(busy || machine == nil)
                .help("Sync the site database and this simulation’s pool database without searching folders.")
                .accessibilityLabel("Refresh status for \(simulation.name)")
                if let machine {
                    Button("Recover from files") {
                        statusSync.refreshRun(projectUID: project.uid, key: key, machine: machine, recoverFolders: true)
                    }
                    .controlSize(.small)
                    .disabled(busy)
                    .help("Allow a search of this simulation’s output folder or registered logs for missing evidence.")
                }
                if machine == nil {
                    Text("No remote machine recorded.").foregroundStyle(.secondary)
                } else if selected && check?.result == nil {
                    ProgressView().controlSize(.small)
                    Text("Checking \(simulation.details?.machine ?? machine ?? "remote status")…")
                }
            }
            if selected, let result = check?.result {
                statusSyncResult(result, projectUID: project.uid, source: result.source ?? .selection,
                                 canConnect: !busy, run: key)
            }
        }
        .font(.caption)
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
    }

    private func simulationRow(_ simulation: ProjectSimulation, expanded: Bool,
                               project: String? = nil, isNew: Bool = false, report: PoolActivity? = nil) -> some View {
        let recordedStatus = simulation.status.trimmingCharacters(in: .whitespacesAndNewlines)
        let badge = simulation.badge
        let title: String? = if isNew {
            "Newly finished"
        } else if simulation.isFinished && project != nil {
            "Finished"
        } else {
            badge.title
        }
        return HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 3) {
                Text(simulation.name).font(.system(size: 12, weight: .medium)).lineLimit(project == nil ? 1 : 2)
                    .help(simulation.name)
                let activityDate = displayDate(simulation.details?.activityAt, includeTime: true).map {
                    simulation.details?.activityEstimated == true ? "≈ \($0)" : $0
                }
                let subtitle = [simulation.machineName, project, simulation.kind, activityDate]
                    .compactMap { $0 }.joined(separator: " · ")
                if !subtitle.isEmpty {
                    Text(subtitle).font(.caption2).foregroundStyle(.secondary).lineLimit(2)
                        .help(activityDate.map { "Last simulation activity · \($0)" } ?? "Simulation activity time unknown")
                }
                if let report {
                    workerActivity(report)
                }
            }
            Spacer(minLength: 4)
            statusPill(badge.state, title: title)
                .lineLimit(1)
                .frame(maxWidth: 112, alignment: .trailing)
                .help("Recorded status · \(recordedStatus.isEmpty ? "Unknown" : recordedStatus)")
            projectChevron(expanded)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .frame(minHeight: project == nil ? Self.simulationRowHeight : 46)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private func relatedCatalog(_ simulation: ProjectSimulation, in project: ProjectSnapshot) -> some View {
        if let related = simulation.details?.relatedUids, !related.isEmpty {
            let ids = Set(related)
            let projects = snapshot?.projects.filter { $0.simulationKey(simulation.uid) == project.simulationKey(simulation.uid) } ?? [project]
            let objects = Dictionary((projects.flatMap { $0.catalog ?? [] }).filter { ids.contains($0.uid) }.map { ($0.uid, $0) },
                                     uniquingKeysWith: { first, _ in first })
            let groups = Dictionary(grouping: related.compactMap { objects[$0] }, by: \.category)
            ForEach(["Figures", "Slides & presentations", "Papers & documents", "Analyses"], id: \.self) { category in
                if let items = groups[category] {
                    DisclosureGroup("\(category) (\(items.count.formatted()))") {
                        catalogList(items)
                    }
                    .font(.caption)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                }
            }
        }
    }

    private func catalogList(_ objects: [ProjectCatalogObject]) -> some View {
        let visible = recordSort.sorted(objects, name: \.name, date: \.recordedAt)
        return LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(visible) { object in
                if object.id != visible.first?.id { rowDivider }
                HStack(alignment: .top, spacing: 8) {
                    DisclosureGroup {
                        VStack(alignment: .leading, spacing: 8) {
                            if let path = object.path { catalogFile("Recorded location", path) }
                            ForEach(object.files.filter { $0.path != object.path }) { file in
                                catalogFile(file.kind.replacingOccurrences(of: "_", with: " ").capitalized, file.path)
                            }
                            if object.files.isEmpty && object.path == nil {
                                Text("No file path recorded.").foregroundStyle(.secondary)
                            }
                        }
                        .font(.caption)
                        .padding(.top, 6)
                    } label: {
                        HStack(alignment: .top, spacing: 7) {
                            if object.category == "Emails" {
                                Image(systemName: catalogIcon(object.category))
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                    .accessibilityHidden(true)
                            }
                            VStack(alignment: .leading, spacing: 3) {
                                Text(object.name).font(.system(size: 12, weight: .medium)).lineLimit(2)
                                if recordSort.isChronological, let date = displayDate(object.recordedAt, includeTime: true) {
                                    Text(date).font(.caption2).foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                    if object.kind == "development_change", let stage = object.status, !stage.isEmpty {
                        statusPill("idle", title: stage.capitalized)
                    }
                    if let url = primaryCatalogURL(object) {
                        openCatalogFile(url, title: object.name)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
            }
        }
        .background(panelFill, in: RoundedRectangle(cornerRadius: 8))
    }

    private func primaryCatalogURL(_ object: ProjectCatalogObject) -> URL? {
        ([object.path].compactMap { $0 } + object.files.map(\.path)).lazy.compactMap(viewableFile).first
    }

    private func catalogFile(_ title: String, _ path: String) -> some View {
        HStack(alignment: .top) {
            pathLine(title, path)
            Spacer(minLength: 5)
            if let url = viewableFile(path) { openCatalogFile(url, title: title) }
        }
    }

    private func viewableFile(_ path: String) -> URL? {
        if let url = URL(string: path), url.scheme == "https", url.host != nil { return url }
        guard path.hasPrefix("/") else { return nil }
        let url = URL(fileURLWithPath: path)
        let extensions = ["pdf", "png", "jpg", "jpeg", "svg", "webp", "html", "htm", "ppt", "pptx", "key", "odp", "docx"]
        return extensions.contains(url.pathExtension.lowercased()) && FileManager.default.fileExists(atPath: path) ? url : nil
    }

    private func openCatalogFile(_ url: URL, title: String) -> some View {
        Button {
            NSWorkspace.shared.open(url)
        } label: {
            Image(systemName: "arrow.up.right.square").foregroundStyle(accent)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Open \(title)")
        .help("Open \(url.lastPathComponent)")
    }

    private func workerActivity(_ activity: PoolActivity) -> some View {
        let values = ["Worker reports \(activity.status.lowercased())", "Scheduler unverified",
                      activity.attemptId.map { "Attempt \($0)" },
                      activity.completedStep.map { "Step \($0.formatted())" },
                      displayDate(activity.observedAt, includeTime: true)]
        return Text(values.compactMap { $0 }.joined(separator: " · "))
            .font(.caption2).foregroundStyle(amber).fixedSize(horizontal: false, vertical: true)
    }

    private func attemptDetails(_ attempt: RecordedAttempt) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            let label = attempt.attemptId.map { "Attempt \($0)" } ?? "Recorded execution"
            detailLine(label, attempt.status)
            if let job = attempt.jobId { detailLine("Job ID", job) }
            if let start = displayDate(attempt.startedAt, includeTime: true) { detailLine("Started", start) }
            if let end = displayDate(attempt.finishedAt, includeTime: true) { detailLine("Finished", end) }
            if let step = attempt.completedStep { detailLine("Completed step", step.formatted()) }
            if let step = attempt.savedStep { detailLine("Checkpoint step", step.formatted()) }
            if let path = attempt.checkpointPath { pathLine("Checkpoint", path) }
            if let reason = attempt.stopReason { detailLine("Stop reason", reason) }
            if let code = attempt.exitCode { detailLine("Exit code", String(code)) }
            if let date = displayDate(attempt.observedAt, includeTime: true) { detailLine("Observed", date) }
        }
        .padding(.vertical, 4)
    }

    private func simulationDetails(_ simulation: ProjectSimulation) -> some View {
        let details = simulation.details
        let status = simulation.status.trimmingCharacters(in: .whitespacesAndNewlines)
        return VStack(alignment: .leading, spacing: 7) {
            Text(simulation.name).font(.caption).textSelection(.enabled)
            detailLine("Recorded status", status.isEmpty ? "Unknown" : status)
            detailLine("Last simulation activity", displayDate(details?.activityAt, includeTime: true) ?? "Unknown")
            if let source = details?.activitySource { detailLine("Activity evidence", source) }
            detailLine("Last status check", displayDate(details?.observedAt, includeTime: true) ?? "Unknown")
            detailLine("Last database modification", displayDate(details?.updatedAt ?? simulation.updatedAt, includeTime: true) ?? "Unknown")
            if let decision = simulation.reviewDecision { detailLine("Review decision", decision) }
            if let note = simulation.reviewNote, !note.isEmpty { detailLine("Review note", note) }
            if let machine = simulation.machineName { detailLine("Machine", machine) }
            if let job = details?.jobId { detailLine("Recorded job ID", job) }
            if let jobs = details?.dependentJobIds, !jobs.isEmpty {
                detailLine("Recorded dependent jobs", jobs.joined(separator: ", "))
            }
            if let attempts = details?.attempts, !attempts.isEmpty {
                DisclosureGroup("Recent attempts (\(attempts.count))") {
                    ForEach(attempts.indices, id: \.self) { index in
                        if index > 0 { Divider() }
                        attemptDetails(attempts[index])
                    }
                }
                .font(.caption)
            }
            if let path = details?.runPath { pathLine("Run path", path) }
            if let scientificStatus = details?.scientificStatus { detailLine("Scientific status", scientificStatus) }
            if let state = details?.archiveState, let badge = ArchiveBadge(rawValue: state) {
                detailLine("Archive", badge == .unarchived ? "No archive recorded" : badge.title)
            }
            if let status = details?.archiveStatus { detailLine("Recorded archive status", status) }
            if let path = details?.archivePath { pathLine("Archive location", path) }
            if let files = details?.files, !files.isEmpty {
                let count = details?.fileCount ?? files.count
                DisclosureGroup("Recorded files (\(count.formatted()))") {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(files) { file in
                            pathLine(file.kind.replacingOccurrences(of: "_", with: " "), file.path)
                        }
                        if count > files.count {
                            Text("Showing \(files.count.formatted()) of \(count.formatted()) recorded files")
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.top, 6)
                }
                .font(.caption)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(panelFill)
    }

    @ViewBuilder
    private func simulationReviewActions(_ simulation: ProjectSimulation, project: ProjectSnapshot,
                                         database: String, version: String) -> some View {
        if simulation.canReopen == true {
            Button("Reopen") {
                statusSync.saveReview(projectUID: project.uid, databasePath: database, runUID: simulation.uid,
                                      version: version, decision: "reopen", note: "")
            }
            .disabled(statusSync.isSavingReview)
            .padding(.horizontal, 10)
            .padding(.bottom, 8)
        } else if simulation.canDismiss == true {
            if reviewingSimulation == simulation.uid {
                VStack(alignment: .leading, spacing: 6) {
                    if simulation.staleActivity == true {
                        Text("The last recorded activity is stale. Dismiss this attempt if it needs no further review.")
                            .foregroundStyle(.secondary)
                    }
                    dismissalControls(cancel: { reviewingSimulation = nil }) { decision in
                        statusSync.saveReview(projectUID: project.uid, databasePath: database,
                                              runUID: simulation.uid, version: version,
                                              decision: decision, note: reviewNote)
                    }
                }
                .disabled(statusSync.isSavingReview)
                .padding(10)
            } else {
                Button("Dismiss…") {
                    reviewingPool = nil
                    reviewNote = ""
                    reviewingSimulation = simulation.uid
                }
                .disabled(statusSync.isSavingReview)
                .padding(.horizontal, 10)
                .padding(.bottom, 8)
            }
        }
    }

    @ViewBuilder
    private func dismissalControls(cancel: @escaping () -> Void, save: @escaping (String) -> Void) -> some View {
        TextField("Optional review note", text: $reviewNote)
        HStack(spacing: 8) {
            Menu("Dismiss") {
                Button("Failed attempt reviewed") { save("accepted_failure") }
                Button("No longer pursuing") { save("put_aside") }
            }
            Button("Cancel", action: cancel)
        }
    }

    private func storageView(_ snapshot: Snapshot) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                sectionTitle("Storage by machine")
                Spacer()
                if !isDemo { JobTrackingMenu(store: statusSync.jobTracking, machines: remoteQuotas.supportedMachines) }
            }
            if !isDemo { JobTrackingIssues(store: statusSync.jobTracking) }
            if snapshot.machines.isEmpty {
                Text("No machine storage records are available.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(12)
            }
            ForEach(recordSort.sorted(snapshot.machines, name: \.name, date: \.updatedAt)) { machine in
                machineCard(machine)
            }
            archiveQueueLink.frame(maxWidth: .infinity, alignment: .trailing)
        }
    }

    private func archiveDetails(_ machine: MachineSnapshot) -> some View {
        let archives = recordSort.sorted((machine.storage ?? []).filter { $0.kind == "archive" },
                                         name: \.name, date: \.observedAt)
        let simulations = archives.filter(\.isSimulationArchive)
        let other = archives.filter { !$0.isSimulationArchive }
        let quotas = archiveQuotas(machine)
        return VStack(alignment: .leading, spacing: 8) {
            if !simulations.isEmpty {
                detailLine("Fully archived runs", machine.archivedRuns.formatted())
            }
            if let size = machine.knownArchiveBytes, let measured = machine.measuredArchives {
                Text("\(bytes(size)) measured across \(measured.formatted()) of \(machine.archiveRecords.formatted()) archive records")
                    .font(.caption).foregroundStyle(.secondary)
            } else if !archives.isEmpty {
                Text("Archive volume unrecorded").font(.caption).foregroundStyle(.secondary)
            }
            if !quotas.isEmpty {
                DisclosureGroup("HPSS quota by project") {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(quotas, id: \.scope) { quota in
                            quotaReading(scope: quota.scope, used: quota.usedBytes, limit: quota.limitBytes)
                        }
                        if let date = displayDate(remoteQuotas.results[machine.id]?.observedAt, includeTime: true) {
                            Text("Quota checked \(date)").font(.caption2).foregroundStyle(.secondary)
                        }
                    }
                    .padding(.top, 6)
                }
                .font(.caption)
            } else if machine.id == "perlmutter" && !isDemo {
                Text("HPSS quota unavailable").font(.caption).foregroundStyle(.secondary)
            }
            if simulations.isEmpty {
                Text("No simulation archive records.").font(.callout).foregroundStyle(.secondary)
            } else {
                sectionTitle("Simulation archive records")
                archiveList(simulations)
            }
            if !other.isEmpty {
                sectionTitle("Other archive records")
                archiveList(other)
            }
        }
    }

    private func archiveList(_ archives: [StorageRecord]) -> some View {
        LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(archives) { archive in
                if archive.id != archives.first?.id { rowDivider }
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 8) {
                        pathLine("Source directory", archive.path)
                        if let status = archive.archiveStatus { detailLine("Recorded archive status", status) }
                        if let path = archive.archivePath { pathLine("Archive location", path) }
                        if let size = archive.sizeBytes { detailLine("Measured archive size", bytes(size)) }
                        if let note = archive.archiveDetail ?? archive.note, note != "Archive recorded" {
                            Text(note).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    .padding(.top, 7)
                } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(archive.name).font(.system(size: 12, weight: .medium)).lineLimit(2)
                        let badge = archive.archiveState.flatMap { ArchiveBadge(rawValue: $0) }
                        let details = [badge?.title, archive.archiveKindLabel, displayDate(archive.observedAt)].compactMap { $0 }
                        if !details.isEmpty {
                            Text(details.joined(separator: " · ")).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
                .padding(.horizontal, 11)
                .padding(.vertical, 8)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
    }

    private func detailBackLabel(_ detail: Detail) -> String {
        if case .projectObjects = detail { return "Project" }
        return tab.rawValue
    }

    @ViewBuilder
    private func detailContent(_ detail: Detail, in snapshot: Snapshot, projectSelection: ProjectSimulationSelection?) -> some View {
        switch detail {
        case .project(let uid):
            if let project = snapshot.projects.first(where: { $0.uid == uid }) {
                projectCatalog(project, in: snapshot)
            } else {
                Text("This project is unavailable.").foregroundStyle(.secondary)
            }
        case .projectObjects(let uid, let category):
            if let project = snapshot.projects.first(where: { $0.uid == uid }) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack {
                        Text(category).font(.title2.weight(.semibold))
                        Spacer(minLength: 6)
                        RecordSortButtons(order: $recordSort)
                    }
                    Text(project.name).font(.caption).foregroundStyle(.secondary)
                }
                if let projectSelection {
                    projectSimulations(projectSelection, project: project)
                } else {
                    catalogList((project.catalog ?? []).filter { $0.category == category })
                }
            } else {
                Text("This project is unavailable.").foregroundStyle(.secondary)
            }
        case .machine(let id):
            if let machine = snapshot.machines.first(where: { $0.id == id }) {
                HStack {
                    Text(machine.name).font(.title2.weight(.semibold))
                    quotaRefreshButton(machine)
                    Spacer()
                    RecordSortButtons(order: $recordSort)
                    archiveQueueLink
                }
                machineDetails(machine)
                storageRecords(machine)
            } else {
                Text("This machine is no longer in the snapshot.").foregroundStyle(.secondary)
            }
        case .archiveQueue:
            archiveQueueView(snapshot)
        case .folderReview:
            FolderReviewView(store: statusSync) { displayDate($0, includeTime: true) }
        case .remoteSync:
            if let batch = statusSync.batch {
                HStack {
                    Text("Remote sync details").font(.title2.weight(.semibold))
                    Spacer()
                    RecordSortButtons(order: $recordSort)
                }
                ForEach(recordSort.sorted(batch.targets, name: \.projectName, date: { _ in nil as String? })) { target in
                    if let result = batch.results[target.id] {
                        VStack(alignment: .leading, spacing: 8) {
                            sectionTitle(target.title)
                            statusSyncResult(result, projectUID: target.projectUID, source: result.source ?? target.source,
                                             canConnect: !batch.isRunning, selectionID: target.selection == nil ? nil : target.id)
                        }
                        .padding(12)
                        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
                    } else if batch.isRunning && batch.targets[batch.completed].id == target.id {
                        VStack(alignment: .leading, spacing: 8) {
                            sectionTitle(target.title)
                            HStack(spacing: 7) {
                                ProgressView().controlSize(.small).accessibilityHidden(true)
                                Text(target.source.progressLabel).font(.caption)
                            }
                        }
                    }
                }
            }
        }
    }

    private func statusCheckRunning(_ project: ProjectSnapshot) -> Bool {
        statusSync.operations[project.uid] != nil || statusSync.batch?.isRunning == true
    }

    @ViewBuilder
    private func projectCheckMenu(_ project: ProjectSnapshot) -> some View {
        let selection = filteredProjectSimulations(project)
        let filtered = simulationFilter != .all || selection.selectedKind != nil
        let sources = StatusSyncSource.allCases.filter { !filtered && project.supportsSyncSource($0) }
        let targets = selection.targets
        if statusSync.operations[project.uid] != nil {
            ProgressView().controlSize(.small).padding(.trailing, 11)
                .accessibilityLabel("Checking project status")
        } else if filtered || !sources.isEmpty || !targets.isEmpty {
            Menu {
                if filtered || !targets.isEmpty {
                    let preparedOnly = !targets.isEmpty && targets.allSatisfy { $0.selection?.preparedOnly == true }
                    let title = filtered ? "Check matching simulations" : StatusSyncSource.selection.actionTitle
                    Button(preparedOnly ? "Sync prepared jobs" : title) {
                        statusSync.refreshAll(targets)
                        detail = .remoteSync
                    }
                    .disabled(selectionDisabled(targets))
                }
                ForEach(sources, id: \.self) { source in
                    Button(source.actionTitle) {
                        statusSync.refresh(projectUID: project.uid, source: source)
                    }
                }
            } label: {
                Label("Check status", systemImage: "arrow.clockwise")
                    .labelStyle(.iconOnly)
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .controlSize(.small)
            .padding(.trailing, 10)
            .disabled(statusCheckRunning(project) || (filtered && targets.isEmpty))
            .help(filtered ? selectionHelp(targets) : "Check project status")
            .accessibilityLabel("Check status for \(project.name)")
        }
    }

    private func statusSyncResult(_ result: StatusSyncResult, projectUID: String, source: StatusSyncSource,
                                  canConnect: Bool, run: SimulationKey? = nil,
                                  selectionID: StatusSyncTarget.ID? = nil) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(source.resultTitle).fontWeight(.medium)
                Spacer(minLength: 0)
                if result.state == "connect_required", source != .selection {
                    Button("Connect…") {
                        connectForStatusSync(projectUID: projectUID, source: source, result: result, run: run,
                                             selectionID: selectionID)
                    }
                    .disabled(!canConnect)
                    .help("Open Terminal to connect to \(source.machineName)")
                    .accessibilityLabel("Connect to \(source.machineName)")
                }
            }
            if let counts = statusSyncCounts(result) {
                Text(counts).monospacedDigit().foregroundStyle(.secondary)
            }
            if !result.message.isEmpty {
                Text(result.message)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            if let claims = result.reportedActive, !claims.isEmpty {
                DisclosureGroup("\(claims.count) worker reports awaiting scheduler confirmation") {
                    ForEach(claims) { claim in
                        VStack(alignment: .leading, spacing: 2) {
                            Text(claim.name)
                            workerActivity(claim)
                        }
                    }
                }
            }
            if let changes = result.changes, !changes.isEmpty {
                DisclosureGroup("\(changes.count) saved status changes") {
                    VStack(alignment: .leading, spacing: 5) {
                        ForEach(recordSort.sorted(changes, name: \.name, date: { _ in nil as String? })) { change in
                            HStack(alignment: .firstTextBaseline) {
                                Text(change.name)
                                Spacer(minLength: 8)
                                Text("\(change.previousStatus) → \(change.status)")
                                    .foregroundStyle(.secondary)
                                    .layoutPriority(1)
                            }
                            .help(change.evidence ?? "")
                        }
                    }
                    .padding(.top, 5)
                }
            }
        }
        .font(.caption)
    }

    private func statusSyncCounts(_ result: StatusSyncResult) -> String? {
        var counts: [String] = []
        if let reconciled = result.reconciled {
            if let jobs = result.discovered, jobs > 0 {
                counts.append(jobs == 1 ? "1 new job" : "\(jobs) new jobs")
            }
            counts += ["\(reconciled) reconciled at the site", "\(result.recorded ?? 0) saved locally"]
        } else if let applied = result.applied, let recorded = result.recorded, recorded > 0 {
            counts += ["\(applied) changed", "\(recorded) observations saved"]
        } else if let checked = result.checked, checked > 0 {
            counts.append("\(checked) checked")
        }
        if let checked = result.preparedChecked {
            counts.append(checked == 1 ? "1 prepared job checked" : "\(checked) prepared jobs checked")
        }
        if let missing = result.preparedMissing {
            counts.append(missing == 1 ? "1 missing registration" : "\(missing) missing registrations")
        }
        if let unverified = result.unverified, unverified > 0 {
            counts.append("\(unverified) unverified")
        } else if let skipped = result.skipped, skipped > 0 {
            counts.append("\(skipped) skipped")
        }
        return counts.isEmpty ? nil : counts.joined(separator: " · ")
    }

    private func connectForStatusSync(projectUID: String, source: StatusSyncSource, result: StatusSyncResult,
                                      run: SimulationKey?, selectionID: StatusSyncTarget.ID?) {
        guard source != .selection,
              let login = remoteQuotas.openLogin(machineID: source.machineName.lowercased(),
                                                 sshHost: result.sshHost, connectArgs: result.connectArgs) else { return }
        let message = login.opened
            ? "Finish signing in, then retry the check."
            : "Open Terminal and run \(login.command), then retry the check."
        statusSync.updateConnectionMessage(
            projectUID: projectUID, source: source, run: run, selectionID: selectionID,
            message: source.machineName == "Perlmutter" ? "\(message) Renew your NERSC SSH certificate with sshproxy if needed." : message
        )
    }

    private func alertRow(_ alert: SnapshotAlert) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: "exclamationmark.circle.fill")
                .font(.system(size: 13))
                .foregroundStyle(amber)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text(alert.title).font(.system(size: 12, weight: .semibold))
                Text(alert.detail)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
            .multilineTextAlignment(.leading)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(10)
        .contentShape(Rectangle())
    }

    private func machineCard(_ machine: MachineSnapshot) -> some View {
        let expanded = expandedMachines.contains(machine.id)
        let archivesExpanded = expandedArchives.contains(machine.id)
        return VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Image(systemName: "externaldrive")
                    .foregroundStyle(accent)
                    .accessibilityHidden(true)
                Text(machine.name).font(.system(size: 13, weight: .semibold))
                quotaRefreshButton(machine)
            }
            filesystemSummary(machine, expanded: expanded)
            quotaFeedback(machine)
            if expanded {
                VStack(alignment: .leading, spacing: 6) {
                    quotaReadings(machine)
                    HStack(spacing: 12) {
                        Button("Remote runs (\(machine.remoteRuns.formatted()))") {
                            storageFilter = .remote
                            detail = .machine(machine.id)
                        }
                        Button("Measurements (\(machine.measuredRuns.formatted()))") {
                            storageFilter = .disk
                            detail = .machine(machine.id)
                        }
                    }
                    .buttonStyle(.borderless)
                    .font(.caption)
                }
                .padding(.leading, 16)
                .padding(.vertical, 4)
            }
            archiveSummary(machine, expanded: archivesExpanded)
            if archivesExpanded {
                archiveDetails(machine)
                    .padding(.leading, 16)
                    .padding(.top, 4)
            }
        }
        .padding(11)
        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
    }

    private func filesystemSummary(_ machine: MachineSnapshot, expanded: Bool) -> some View {
        let quotas = StorageQuotaSummary.summaries(machine: machine, remote: isDemo ? nil : remoteQuotas.results[machine.id])
        return HStack(spacing: 7) {
            storageDisclosureButton("Filesystem", icon: "folder", expanded: expanded,
                                    accessibilityLabel: "\(machine.name) filesystem details") {
                if expanded { expandedMachines.remove(machine.id) }
                else { expandedMachines.insert(machine.id) }
            }
            HStack(spacing: 12) {
                ForEach(quotas, id: \.label) { summary in quotaSummary(summary) }
            }
            Spacer(minLength: 0)
        }
        .font(.system(size: 11))
        .padding(.leading, 16)
        .padding(.vertical, 2)
    }

    private func archiveQuotas(_ machine: MachineSnapshot) -> [RemoteQuota] {
        guard !isDemo else { return [] }
        return remoteQuotas.results[machine.id]?.quotas.filter(\.isArchive) ?? []
    }

    private func archiveSummary(_ machine: MachineSnapshot, expanded: Bool) -> some View {
        let recorded = "\(machine.archiveRecords.formatted()) recorded"
        let volume = machine.knownArchiveBytes.map { "\(bytes($0, maximumFractionDigits: 0)) measured" }
        let quotas = archiveQuotas(machine)
        let maxUsage = quotas.compactMap(\.usageFraction).max()
        let usage = maxUsage.map { fraction in
            let percent = fraction.formatted(.percent.precision(.fractionLength(0...1)))
            return quotas.count > 1 ? "HPSS max \(percent)" : "HPSS \(percent)"
        }
        return HStack(spacing: 7) {
            storageDisclosureButton("Archives", icon: "archivebox", expanded: expanded,
                                    accessibilityLabel: "\(machine.name) archives") {
                if expanded { expandedArchives.remove(machine.id) }
                else { expandedArchives.insert(machine.id) }
            }
            Text(recorded).foregroundStyle(.secondary)
            if let volume { Text(volume).foregroundStyle(.secondary) }
            if let usage { Text(usage).foregroundStyle((maxUsage ?? 0) >= 0.9 ? amber : .secondary) }
            Spacer(minLength: 0)
        }
        .font(.system(size: 11))
        .monospacedDigit()
        .lineLimit(1)
        .minimumScaleFactor(0.9)
        .padding(.leading, 16)
        .padding(.vertical, 2)
    }

    private func storageDisclosureButton(
        _ title: String, icon: String, expanded: Bool, accessibilityLabel: String, action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Label(title, systemImage: icon).fixedSize(horizontal: true, vertical: false)
                Spacer(minLength: 4)
                Image(systemName: expanded ? "chevron.down" : "chevron.right")
                    .font(.system(size: 8, weight: .semibold))
                    .frame(width: 9)
                    .accessibilityHidden(true)
            }
            .frame(width: 92)
        }
        .buttonStyle(.bordered)
        .controlSize(.small)
        .fixedSize(horizontal: true, vertical: false)
        .accessibilityLabel(accessibilityLabel)
        .accessibilityValue(expanded ? "Expanded" : "Collapsed")
    }

    private func quotaSummary(_ summary: StorageQuotaSummary) -> some View {
        let fraction = summary.reading?.usageFraction
        let percent = fraction.map { $0.formatted(.percent.precision(.fractionLength(0))) }
        return HStack(spacing: 4) {
            Text(summary.label).foregroundStyle(.secondary)
            Text(percent ?? "—").fontWeight(.semibold).monospacedDigit()
                .foregroundStyle((fraction ?? 0) >= 0.9 ? amber : .primary)
        }
        .font(.system(size: 11))
        .help(summary.reading.map { "\($0.scope) · \(bytes($0.usedBytes)) of \(bytes($0.limitBytes))\(summary.isRecorded ? " · Recorded quota" : "")" }
            ?? "\(summary.label) quota unavailable")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(summary.label)
        .accessibilityValue(percent ?? "Quota unavailable")
    }

    private func machineDetails(_ machine: MachineSnapshot) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            sectionTitle(machine.storageScope.map { "\($0) storage" } ?? "Recorded storage")
            detailLine("Remote runs", machine.remoteRuns.formatted())
            detailLine("Archive entries", machine.archiveRecords.formatted())
            detailLine("Fully archived runs", machine.archivedRuns.formatted())
            detailLine("Recorded disk usage", machine.knownBytes.map { bytes($0) } ?? "Unknown")
            if machine.knownBytes != nil, let date = displayDate(machine.updatedAt) {
                detailLine("Disk measurement recorded", date)
            }
            quotaReadings(machine)
            quotaFeedback(machine)
        }
        .padding(12)
        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
    }

    @ViewBuilder
    private func quotaRefreshButton(_ machine: MachineSnapshot) -> some View {
        if !isDemo && remoteQuotas.supports(machineID: machine.id) {
            if remoteQuotas.refreshing.contains(machine.id) {
                ProgressView()
                    .controlSize(.small)
                    .frame(width: 22, height: 22)
                    .accessibilityLabel("Checking \(machine.name) quota")
            } else {
                Button {
                    remoteQuotas.refresh(machineID: machine.id)
                } label: {
                    Image(systemName: "arrow.clockwise").frame(width: 22, height: 22)
                }
                .buttonStyle(.borderless)
                .help("Refresh \(machine.name) quota")
                .accessibilityLabel("Refresh \(machine.name) quota")
            }
        }
    }

    @ViewBuilder
    private func quotaReadings(_ machine: MachineSnapshot) -> some View {
        let remote = isDemo ? nil : remoteQuotas.results[machine.id]
        let diskQuotas = (remote?.quotas ?? []).filter { !$0.isArchive }
        let recorded = StorageQuotaSummary.summaries(machine: machine, remote: remote)
            .first { $0.isRecorded }?.reading
        if !diskQuotas.isEmpty {
            let quotas = diskQuotas.sorted { $0.isHome && !$1.isHome }
            ForEach(Array(quotas.enumerated()), id: \.offset) { _, quota in
                quotaReading(scope: quota.scope, used: quota.usedBytes, limit: quota.limitBytes)
            }
            if let date = displayDate(remote?.observedAt, includeTime: true) {
                Text("Quota checked \(date)")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
        if let recorded {
            quotaReading(scope: recorded.scope, used: recorded.usedBytes, limit: recorded.limitBytes)
            if let date = displayDate(machine.updatedAt) {
                Text("Quota recorded \(date)").font(.caption2).foregroundStyle(.secondary)
            }
        } else if diskQuotas.isEmpty {
            Text("Quota unknown").font(.system(size: 11)).foregroundStyle(.secondary)
        }
    }

    private func quotaReading(scope: String, used: Int64, limit: Int64) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            if limit > 0 {
                detailLine(scope, "\(bytes(used)) of \(bytes(limit))")
                quotaBar(used: used, limit: limit)
            } else {
                detailLine(scope, "\(bytes(used)) used · quota limit unavailable")
            }
        }
    }

    @ViewBuilder
    private func quotaFeedback(_ machine: MachineSnapshot) -> some View {
        if !isDemo, let result = remoteQuotas.results[machine.id], result.state != "ok" {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(result.message)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if result.state == "connect_required" {
                    Button("Connect…") {
                        remoteQuotas.connect(machineID: machine.id)
                    }
                    .buttonStyle(.borderless)
                    .help("Open Terminal to connect to \(machine.name)")
                    .accessibilityLabel("Connect to \(machine.name)")
                    .disabled(remoteQuotas.refreshing.contains(machine.id))
                }
            }
        }
    }

    private func quotaBar(used: Int64, limit: Int64) -> some View {
        let fraction = Double(used) / Double(limit)
        return ProgressView(value: min(1, max(0, fraction)))
            .controlSize(.small)
            .tint(fraction >= 0.9 ? amber : accent)
            .accessibilityLabel("Quota usage")
            .accessibilityValue(fraction.formatted(.percent.precision(.fractionLength(0))))
    }

    private func storageRecords(_ machine: MachineSnapshot) -> some View {
        let records = recordSort.sorted((machine.storage ?? []).filter { $0.kind == storageFilter.rawValue },
                                        name: \.name, date: \.observedAt)
        return VStack(alignment: .leading, spacing: 8) {
            Picker("Storage records", selection: $storageFilter) {
                ForEach(StorageFilter.allCases, id: \.self) { Text($0.title).tag($0) }
            }
            .labelsHidden()
            .pickerStyle(.segmented)
            if storageFilter == .remote && !records.isEmpty {
                HStack(spacing: 9) {
                    ForEach(ArchiveBadge.allCases, id: \.self) { badge in
                        Label(badge == .review ? "Review" : badge.title, systemImage: badge.symbol)
                            .foregroundStyle(archiveColor(badge))
                    }
                }
                .font(.system(size: 10))
                .accessibilityElement(children: .contain)
                .accessibilityLabel("Archive status legend")
            }
            if records.isEmpty {
                Text("No \(storageFilter.title.lowercased()) recorded.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(8)
            } else {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(records) { record in
                        if record.id != records.first?.id { rowDivider }
                        storageRecordRow(record, machine: machine)
                        .padding(.horizontal, 11)
                        .padding(.vertical, 8)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
            }
        }
    }

    private func storageRecordRow(_ record: StorageRecord, machine: MachineSnapshot) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                if record.kind == "remote" {
                    let entry = ArchiveQueueEntry(machineID: machine.id, machineName: machine.name,
                                                  path: record.path, name: record.name)
                    runArchiveButton(record, entry: entry)
                }
                Text(record.name).font(.system(size: 12, weight: .medium))
            }
            storagePath(record.path)
            if record.kind == "archive", let status = record.archiveStatus {
                detailLine("Recorded archive status", status)
            }
            if record.kind != "remote", let path = record.archivePath { storagePath(path) }
            if let size = record.sizeBytes {
                Text([bytes(size), displayDate(record.observedAt)].compactMap { $0 }.joined(separator: " · "))
                    .font(.caption)
            } else if let date = displayDate(record.observedAt) {
                Text(date).font(.caption)
            }
            if let note = record.kind == "remote" ? nil : (record.archiveDetail ?? record.note) {
                Text(note).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    private func storagePath(_ path: String) -> some View {
        Text(path)
            .font(.system(size: 10, design: .monospaced))
            .foregroundStyle(.secondary)
            .textSelection(.enabled)
    }

    private func archiveColor(_ badge: ArchiveBadge) -> Color {
        switch badge {
        case .unarchived: Color.secondary
        case .queued: blue
        case .archived: accent
        case .review: amber
        }
    }

    private func runArchiveButton(_ record: StorageRecord, entry: ArchiveQueueEntry) -> some View {
        let stored = ArchiveBadge(rawValue: record.archiveState ?? "") ?? .unarchived
        let flagged = archiveQueue.contains(machineID: entry.machineID, path: entry.path)
        let badge = flagged && stored != .archived ? ArchiveBadge.queued : stored
        let action = flagged ? "Remove from archive queue" : "Flag for archiving"
        let status = record.archiveStatus.map { "Recorded archive status · \($0)" }
        let help = [badge.title, status, record.archiveDetail].compactMap { $0 }.joined(separator: "\n")
        let icon = Image(systemName: badge.symbol)
            .font(.system(size: 13))
            .foregroundStyle(archiveColor(badge))
            .frame(width: 18, height: 18)
            .contentShape(Rectangle())

        return Group {
            if stored == .archived && !flagged {
                icon.help(help)
                    .accessibilityLabel(badge.title)
            } else {
                Button {
                    setArchiveFlag(!flagged, entry: entry)
                } label: {
                    icon
                }
                .buttonStyle(.plain)
                .help(help + "\n" + action)
                .accessibilityLabel("\(action) for \(record.name)")
                .accessibilityValue(badge.title)
            }
        }
    }

    private var archiveQueueLink: some View {
        Button {
            archiveExportMessage = nil
            detail = .archiveQueue
        } label: {
            Label("Archive queue (\(archiveQueue.entries.count))", systemImage: "tray")
                .font(.system(size: 11, weight: .medium))
        }
        .buttonStyle(.borderless)
    }

    private func archiveQueueView(_ snapshot: Snapshot) -> some View {
        let runs = Dictionary(uniqueKeysWithValues: snapshot.machines.flatMap { machine in
            (machine.storage ?? []).filter { $0.kind == "remote" }.map { record in
                (ArchiveQueueEntry(machineID: machine.id, machineName: machine.name,
                                   path: record.path, name: record.name).id, record)
            }
        })
        let entries = recordSort.sorted(archiveQueue.entries, name: \.name, date: { runs[$0.id]?.observedAt })
        let gxPaths = archiveQueue.entries.compactMap { entry -> String? in
            guard let run = runs[entry.id], run.archivePlanEligible == true, run.archiveState != "archived" else {
                return nil
            }
            return entry.path
        }
        return VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text("Archive queue").font(.title2.weight(.semibold))
                Spacer()
                if !entries.isEmpty {
                    RecordSortButtons(order: $recordSort)
                }
            }
            if let archiveQueueReadError {
                Text(archiveQueueReadError).font(.caption).foregroundStyle(amber)
            }
            if entries.isEmpty {
                Text("Flag a run under Storage → Remote runs to add it here.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            } else {
                if !isDemo {
                    HStack {
                        Text("\(gxPaths.count) for Perlmutter GX planning").font(.caption)
                            .foregroundStyle(.secondary)
                        Spacer()
                        Button("Export GX queue…") { exportArchiveQueue(gxPaths) }
                            .disabled(gxPaths.isEmpty || archiveQueueReadError != nil)
                    }
                }
                if let archiveExportMessage {
                    Text(archiveExportMessage).font(.caption).foregroundStyle(.secondary)
                }
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(entries) { entry in
                        if entry.id != entries.first?.id { rowDivider }
                        HStack(alignment: .top, spacing: 7) {
                            VStack(alignment: .leading, spacing: 4) {
                                Text(entry.name).font(.system(size: 12, weight: .medium))
                                storagePath(entry.path)
                                Text(archiveQueueDescription(entry, run: runs[entry.id]))
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer(minLength: 2)
                            Button {
                                setArchiveFlag(false, entry: entry)
                            } label: {
                                Image(systemName: "minus.circle").frame(width: 20, height: 20)
                            }
                            .buttonStyle(.borderless)
                            .help("Remove from archive queue")
                            .accessibilityLabel("Remove \(entry.name) from archive queue")
                        }
                        .padding(9)
                    }
                }
                .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
            }
        }
    }

    private func archiveQueueDescription(_ entry: ArchiveQueueEntry, run: StorageRecord?) -> String {
        guard let run else { return "\(entry.machineName) · Run record unavailable" }
        if run.archiveState == "archived" { return "\(entry.machineName) · Archived" }
        if run.archivePlanEligible == true { return "\(entry.machineName) · Perlmutter GX planning" }
        return "\(entry.machineName) · Outside Perlmutter GX planning"
    }

    private func setArchiveFlag(_ flagged: Bool, entry: ArchiveQueueEntry) {
        do {
            try archiveQueue.setFlagged(flagged, entry: entry)
            archiveExportMessage = nil
        } catch {
            archiveActionError = error.localizedDescription
        }
    }

    private func exportArchiveQueue(_ paths: [String]) {
        do {
            let data = try gxPlanningList(paths: paths)
            let panel = NSSavePanel()
            panel.allowedContentTypes = [.plainText]
            panel.nameFieldStringValue = "gx-archive-queue.txt"
            panel.prompt = "Export"
            guard panel.runModal() == .OK, let url = panel.url else { return }
            try data.write(to: url, options: .atomic)
            archiveExportMessage = "Exported \(paths.count) GX paths for archive planning."
        } catch {
            archiveActionError = error.localizedDescription
        }
    }

    private func statusPill(_ state: String, title: String? = nil) -> some View {
        let label: String
        let color: Color
        switch state {
        case "running": (label, color) = ("Running", accent)
        case "pending": (label, color) = ("Pending", blue)
        case "completed": (label, color) = ("Completed", accent)
        case "mixed": (label, color) = ("Mixed", amber)
        case "dismissed": (label, color) = ("Dismissed", Color.secondary)
        case "failed": (label, color) = ("Failed", .red)
        case "attention": (label, color) = ("Review", amber)
        case "unavailable": (label, color) = ("Unavailable", Color.secondary)
        case "idle": (label, color) = ("Idle", Color.secondary)
        default: (label, color) = ("Unknown", Color.secondary)
        }
        return Text(title ?? label)
            .font(.system(size: 10, weight: .medium))
            .foregroundStyle(color)
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(color.opacity(0.1), in: Capsule())
    }

    private var panelFill: Color {
        scheme == .dark ? .white.opacity(0.055) : .black.opacity(0.035)
    }

    private var poolSimulationFill: Color {
        blue.opacity(scheme == .dark ? 0.16 : 0.095)
    }

    private var rowDivider: some View { Divider().padding(.horizontal, 11) }
    private func projectChevron(_ expanded: Bool) -> some View {
        Image(systemName: expanded ? "chevron.down" : "chevron.right")
            .font(.system(size: 9, weight: .semibold))
            .foregroundStyle(.tertiary)
            .accessibilityHidden(true)
    }

    private func sectionTitle(_ text: String) -> some View {
        Text(text).font(.system(size: 12, weight: .semibold)).accessibilityAddTraits(.isHeader)
    }

    private func detailLine(_ key: String, _ value: String) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(key).foregroundStyle(.secondary)
            Spacer(minLength: 12)
            Text(value).multilineTextAlignment(.trailing).textSelection(.enabled)
        }
        .font(.system(size: 12))
    }

    private func pathLine(_ title: String, _ path: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            sectionTitle(title)
            Text(path)
                .font(.system(size: 11, design: .monospaced))
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
        }
    }

    private func bytes(_ value: Int64, maximumFractionDigits: Int = 2) -> String {
        let units: [UnitInformationStorage] = [.tebibytes, .gibibytes, .mebibytes, .kibibytes, .bytes]
        let measurement = Measurement(value: Double(value), unit: UnitInformationStorage.bytes)
        let unit = units.first { measurement.converted(to: $0).value >= 1 } ?? .bytes
        return measurement.converted(to: unit).formatted(
            .measurement(width: .abbreviated, usage: .asProvided,
                         numberFormatStyle: .number.precision(.fractionLength(0...maximumFractionDigits)))
        )
    }

    private func displayDate(_ raw: String?, includeTime: Bool = false) -> String? {
        guard let raw, !raw.isEmpty else { return nil }
        let formatter = ISO8601DateFormatter()
        let date = formatter.date(from: raw)
        formatter.formatOptions.insert(.withFractionalSeconds)
        return (date ?? formatter.date(from: raw))?.formatted(
            date: .abbreviated, time: includeTime ? .shortened : .omitted
        ) ?? raw
    }
}
