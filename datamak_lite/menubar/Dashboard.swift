import AppKit
import SwiftUI
import UniformTypeIdentifiers

private typealias DashboardState<Value> = SwiftUI.State<Value>

struct Snapshot: Decodable, Equatable {
    let generatedAt: String
    let mode: String
    let projects: [ProjectSnapshot]
    let machines: [MachineSnapshot]
    let alerts: [SnapshotAlert]
    let hpcStatus: String

    var runningProjects: Int { projects.filter { ($0.running ?? 0) > 0 }.count }
    var pendingProjects: Int { projects.filter { ($0.pending ?? 0) > 0 }.count }
    var completedProjects: Int { projects.filter { $0.state == "completed" }.count }
    var hasAttention: Bool { !alerts.isEmpty || projects.contains { $0.needsReview } }
}

struct ProjectSnapshot: Decodable, Equatable, Identifiable {
    let uid: String
    let name: String
    let profilePath: String?
    let databasePath: String?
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

    var id: String { uid }
    var needsReview: Bool { state == "attention" || state == "unavailable" || (attention ?? 0) > 0 }

    func needsReview(in alerts: [SnapshotAlert], statusChecks: [StatusSyncSource: StatusSyncResult]?) -> Bool {
        needsReview || alerts.contains { $0.projectUid == uid }
            || (state != "completed" && statusChecks?.contains { source, result in
                supportsSyncSource(source) && result.needsReview
            } == true)
    }

    var supportsStatusSync: Bool {
        hasPerlmutter
            && "\(name) \(uid)".lowercased()
                .components(separatedBy: CharacterSet.alphanumerics.inverted)
                .contains("gx")
    }

    var supportsFolderStatusVerification: Bool {
        simulations?.contains { simulation in
            guard simulation.state == "running" || simulation.state == "pending" else { return false }
            if let machine = simulation.details?.machine {
                return machine.caseInsensitiveCompare("Perlmutter") == .orderedSame
            }
            return hasPerlmutter
        } ?? false
    }

    var supportsPolarisStatusSync: Bool {
        machines.contains { $0.caseInsensitiveCompare("Polaris") == .orderedSame }
    }

    func supportsSyncSource(_ source: StatusSyncSource) -> Bool {
        switch source {
        case .database: supportsStatusSync
        case .folders: supportsFolderStatusVerification
        case .polaris: supportsPolarisStatusSync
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
    let memberUids: [String]
    let reviewVersion: String

    var id: String { uid }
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
    let details: ProjectSimulationDetails?

    var id: String { uid }
    var needsReview: Bool { state == "attention" || staleActivity == true }
    var listPriority: Int {
        switch state {
        case "running": 0
        case "pending": 1
        case "attention": 2
        case "completed": 3
        default: 4
        }
    }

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

    var priority: Int {
        switch self {
        case .pool(_, _, let matching): matching.map(\.listPriority).min() ?? 4
        case .poolRecord(let record), .simulation(let record): record.listPriority
        }
    }
}

struct ProjectSimulationDetails: Decodable, Equatable {
    let machine: String?
    let runPath: String?
    let updatedAt: String?
    let observedAt: String?
    let jobId: String?
    let scientificStatus: String?
    let archivePath: String?
    let archiveState: String?
    let files: [ProjectSimulationFile]?
    let fileCount: Int?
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
    let archiveState: String?
    let archiveDetail: String?
    let archivePlanEligible: Bool?
    let archiveSourceKind: String?
    var isArchivedSimulation: Bool { kind == "archive" && archiveSourceKind == "simulation" }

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

struct Dashboard: View {
    static let defaultSize = NSSize(width: 468, height: 564)
    private static let simulationRowHeight: CGFloat = 38

    let snapshot: Snapshot?
    let error: String?
    let isRefreshing: Bool
    let isDemo: Bool
    let lastChecked: Date?
    let hasChanges: Bool
    let onRefresh: () -> Void
    let onHide: () -> Void
    @ObservedObject var archiveQueue: ArchiveQueue
    let archiveQueueReadError: String?
    @ObservedObject var remoteQuotas: RemoteQuotaStore
    @ObservedObject var statusSync: StatusSyncStore
    let presentation: Int
    let resizePanel: ((CGFloat) -> Void)?

    @DashboardState private var tab: Tab = .projects
    @DashboardState private var filter: ProjectFilter = .all
    @DashboardState private var expandedProject: String?
    @DashboardState private var simulationKind: String?
    @DashboardState private var simulationFilter: SimulationFilter = .all
    @DashboardState private var expandedSimulation: String?
    @DashboardState private var expandedPool: String?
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

    private enum Tab: String, CaseIterable { case projects = "Projects", storage = "Storage" }
    private enum Detail: Hashable { case machine(String), archiveQueue, remoteSync }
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
    private enum ProjectFilter {
        case all, running, pending, review, completed

        var listTitle: String {
            switch self {
            case .all: "Registered projects"
            case .running: "Projects with running work"
            case .pending: "Projects with pending work"
            case .review: "Projects to review"
            case .completed: "Completed projects"
            }
        }

        var focusesActivity: Bool { self == .running || self == .pending }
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
        VStack(spacing: 0) {
            header
            if let batch = statusSync.batch {
                remoteSyncSummary(batch)
            }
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
                if let detail {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 15) {
                            Button {
                                self.detail = nil
                            } label: {
                                Label(tab.rawValue, systemImage: "chevron.left")
                            }
                            .buttonStyle(.plain)
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(accent)
                            detailContent(detail, in: snapshot)
                        }
                        .padding(.horizontal, 20)
                        .padding(.vertical, 12)
                    }
                    .id(detail)
                } else {
                    Picker("View", selection: $tab) {
                        ForEach(Tab.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .controlSize(.large)
                    .padding(.horizontal, 20)
                    .padding(.bottom, 8)

                    ScrollView {
                        VStack(alignment: .leading, spacing: 15) {
                            switch tab {
                            case .projects: projectsView(snapshot)
                            case .storage: storageView(snapshot)
                            }
                        }
                        .padding(.horizontal, 20)
                        .padding(.top, 5)
                        .padding(.bottom, 14)
                    }
                    .id(tab)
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
            expandedProject = nil
            expandedSimulation = nil
            expandedPool = nil
            reviewingPool = nil
            reviewingSimulation = nil
            expandedMachines.removeAll()
            expandedArchives.removeAll()
            resizePointerY = nil
        }
        .onChange(of: filter) { _, selection in
            simulationFilter = selection == .review ? .review : .all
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

    private var header: some View {
        let refreshLabel = isDemo ? "Refresh local records" : "Refresh local records and remote quotas"
        return HStack(spacing: 11) {
            ZStack {
                RoundedRectangle(cornerRadius: 11)
                    .fill(accent.opacity(0.13))
                    .frame(width: 41, height: 41)
                Image(systemName: "cylinder.split.1x2")
                    .font(.system(size: 20, weight: .medium))
                    .foregroundStyle(accent)
            }
            .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text("Datamak Lite")
                    .font(.system(size: 21, weight: .semibold))
                Text(isDemo ? "Example project data" : "Local project records")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
            Spacer()
            if !isDemo {
                remoteSyncButton
            }
            if isRefreshing {
                ProgressView()
                    .controlSize(.small)
                    .frame(width: 30, height: 30)
                    .accessibilityLabel("Refreshing")
            } else {
                Button(action: onRefresh) {
                    Image(systemName: "arrow.clockwise")
                        .font(.system(size: 15, weight: .medium))
                        .frame(width: 30, height: 30)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.borderless)
                .help(refreshLabel)
                .accessibilityLabel(refreshLabel)
                .keyboardShortcut("r", modifiers: .command)
            }
        }
        .padding(.horizontal, 20)
        .padding(.top, 17)
        .padding(.bottom, 14)
    }

    private var remoteSyncButton: some View {
        let sources: [StatusSyncSource] = [.folders, .database, .polaris]
        let projects = snapshot?.projects ?? []
        let targets = sources.flatMap { source in
            projects.filter { $0.supportsSyncSource(source) }.map { project in
                StatusSyncTarget(projectUID: project.uid, projectName: project.name, source: source)
            }
        }
        return Button {
            statusSync.refreshAll(targets)
        } label: {
            Label("Sync remote", systemImage: "arrow.triangle.2.circlepath")
        }
        .buttonStyle(.bordered)
        .disabled(targets.isEmpty || statusSync.batch?.isRunning == true || !statusSync.operations.isEmpty)
        .help(targets.isEmpty ? "No registered projects support remote status sync" :
                "Sync remote pool database and simulation statuses")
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
                        .help("Project activity comes from Datamak records. This app checks the local registry.")
                    Text("·").accessibilityHidden(true)
                }
                Button("Hide", action: onHide)
                    .buttonStyle(.borderless)
                    .help("Hide the panel and keep Datamak running")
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
        let alerts = snapshot.alerts
        let projects = snapshot.projects
        let projectUIDs = Set(projects.map(\.uid))
        let standaloneAlerts = alerts.filter { alert in
            guard let uid = alert.projectUid else { return true }
            return !projectUIDs.contains(uid)
        }
        let visibleAlerts = filter == .review ? standaloneAlerts : Array(standaloneAlerts.prefix(2))
        let reviewProjects = Set(projects.filter { project in
            project.needsReview(in: alerts, statusChecks: statusSync.results[project.uid])
        }.map(\.uid))
        let visible = projects.filter { project in
            switch filter {
            case .all: true
            case .running: (project.running ?? 0) > 0
            case .pending: (project.pending ?? 0) > 0
            case .review: reviewProjects.contains(project.uid)
            case .completed: project.state == "completed"
            }
        }
        return VStack(alignment: .leading, spacing: 13) {
            VStack(alignment: .leading, spacing: 6) {
                sectionTitle("Project counts")
                HStack(spacing: 8) {
                    counter("Running", snapshot.runningProjects, icon: "play.circle", color: accent, filter: .running)
                    counter("Pending", snapshot.pendingProjects, icon: "clock", color: blue, filter: .pending)
                    counter("To review", reviewProjects.count, icon: "exclamationmark.circle", color: amber, filter: .review)
                    counter("Completed", snapshot.completedProjects, icon: "checkmark.circle", color: .secondary, filter: .completed)
                }
            }
            .accessibilityElement(children: .contain)

            if !isDemo, statusSync.polarisConnected, projects.contains(where: \.supportsPolarisStatusSync) {
                Label("Polaris connected", systemImage: "link")
                    .font(.caption)
                    .foregroundStyle(accent)
                    .help("Expand a Polaris project to check its PBS status.")
            }

            if !visibleAlerts.isEmpty && (filter == .all || filter == .review) {
                VStack(alignment: .leading, spacing: 7) {
                    HStack {
                        sectionTitle("Needs attention")
                        Spacer()
                        if visibleAlerts.count < standaloneAlerts.count {
                            Button("See all \(standaloneAlerts.count)") { filter = .review }
                                .font(.caption)
                                .buttonStyle(.borderless)
                        }
                    }
                    VStack(spacing: 0) {
                        ForEach(visibleAlerts) { alert in
                            if alert.id != visibleAlerts.first?.id { rowDivider }
                            alertRow(alert)
                        }
                    }
                    .background(attentionFill, in: RoundedRectangle(cornerRadius: 10))
                }
            }

            VStack(alignment: .leading, spacing: 7) {
                HStack {
                    sectionTitle(filter.listTitle)
                    Spacer()
                    Text(visible.count.formatted())
                        .monospacedDigit()
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    if filter != .all {
                        Button("Show all") { filter = .all }
                            .font(.caption)
                            .buttonStyle(.borderless)
                    }
                }
                if visible.isEmpty {
                    Text(projects.isEmpty ? "No Datamak Lite projects are registered." : "No projects in this view.")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .padding(12)
                } else {
                    VStack(spacing: 0) {
                        ForEach(visible) { project in
                            if project.id != visible.first?.id { rowDivider }
                            projectItem(project, alerts: alerts, needsReview: reviewProjects.contains(project.uid))
                        }
                    }
                    .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
                }
            }
        }
        .task(id: presentation) {
            if !isDemo, projects.contains(where: \.supportsPolarisStatusSync) {
                statusSync.probePolarisConnection()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            if !isDemo, projects.contains(where: \.supportsPolarisStatusSync) {
                statusSync.probePolarisConnection()
            }
        }
    }

    private func projectItem(_ project: ProjectSnapshot, alerts: [SnapshotAlert], needsReview: Bool) -> some View {
        let expanded = expandedProject == project.uid
        let related = alerts.filter { $0.projectUid == project.uid }
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 0) {
                Button {
                    expandedProject = expanded ? nil : project.uid
                    simulationKind = nil
                    simulationFilter = filter == .review ? .review : .all
                    expandedSimulation = nil
                    expandedPool = nil
                    reviewingPool = nil
                    reviewingSimulation = nil
                } label: {
                    projectRow(project, alerts: related, expanded: expanded, needsReview: needsReview)
                }
                .buttonStyle(.plain)
                .accessibilityValue(expanded ? "Expanded" : "Collapsed")
                if !isDemo {
                    projectCheckMenu(project)
                }
            }
            .background(needsReview ? attentionFill : .clear, in: RoundedRectangle(cornerRadius: 10))
            if expanded {
                rowDivider
                projectDetails(project, alerts: related)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 9)
                    .background(expandedProjectFill, in: RoundedRectangle(cornerRadius: 8))
                    .padding(.horizontal, 4)
                    .padding(.vertical, 4)
            }
        }
    }

    private func projectDetails(_ project: ProjectSnapshot, alerts: [SnapshotAlert]) -> some View {
        let results = statusSync.results[project.uid] ?? [:]
        return VStack(alignment: .leading, spacing: 8) {
            if let simulations = project.simulations {
                projectSimulations(simulations, project: project)
            }
            DisclosureGroup("Details") {
                VStack(alignment: .leading, spacing: 8) {
                    detailLine("Running", project.running?.formatted() ?? "Unknown")
                    detailLine("Pending", project.pending?.formatted() ?? "Unknown")
                    if let successful = project.successful, let dismissed = project.dismissed {
                        detailLine("Successful", successful.formatted())
                        detailLine("Dismissed", dismissed.formatted())
                    }
                    if let count = project.attention, count > 0 { detailLine("Recorded issues", count.formatted()) }
                    if let date = displayDate(project.updatedAt) { detailLine("Last record update", date) }
                    if let date = displayDate(project.checkedAt) { detailLine("Last status observation", date) }
                    ForEach(alerts) { alert in
                        alertRow(alert)
                    }
                    ForEach(StatusSyncSource.allCases, id: \.self) { source in
                        if let result = results[source] {
                            statusSyncResult(result, projectUID: project.uid, source: source,
                                             canConnect: !statusCheckRunning(project))
                        }
                    }
                    if let path = project.databasePath { pathLine("Project database", path) }
                    if let path = project.profilePath { pathLine("Project profile", path) }
                }
                .padding(.top, 6)
            }
            .font(.caption)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func projectSimulations(_ simulations: [ProjectSimulation], project: ProjectSnapshot) -> some View {
        let poolRecords = project.simulationPools ?? []
        let types = Set((simulations + poolRecords).map { $0.kind ?? "Unspecified" }).sorted()
        let selectedKind = simulationKind.flatMap { types.contains($0) ? $0 : nil }
        let matching = simulations.filter {
            (selectedKind == nil || ($0.kind ?? "Unspecified") == selectedKind) && simulationFilter.includes($0)
        }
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
        let rows = (poolRows + recordRows + individualRows).sorted { lhs, rhs in
            (lhs.priority, lhs.name.lowercased(), lhs.id) < (rhs.priority, rhs.name.lowercased(), rhs.id)
        }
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
                                poolItem(pool, project: project, members: members, matching: visible)
                            case .poolRecord(let record):
                                poolRecordItem(record)
                            case .simulation(let simulation):
                                simulationItem(simulation, project: project)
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
                          members: [ProjectSimulation], matching: [ProjectSimulation]) -> some View {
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
                poolRow(name: pool.name, goal: pool.goal,
                        summary: needsReview == 0 ? count : "\(count) · \(needsReview.formatted()) to review",
                        needsReview: needsReview > 0, expanded: expanded)
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                rowDivider
                if !isDemo, let database = project.databasePath, !eligible.isEmpty {
                    poolReviewAction(pool, project: project, database: database,
                                     eligible: eligible, total: members.count)
                }
                simulationList(matching, project: project)
                    .padding(.leading, 15)
                    .padding(.trailing, 5)
                    .padding(.bottom, 5)
            }
        }
    }

    private func poolRecordItem(_ pool: ProjectSimulation) -> some View {
        let expanded = expandedPool == pool.uid
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedPool = expanded ? nil : pool.uid
                expandedSimulation = nil
                reviewingSimulation = nil
                reviewingPool = nil
            } label: {
                poolRow(name: pool.name, goal: pool.poolGoal, summary: "0 linked simulations",
                        needsReview: pool.needsReview, expanded: expanded)
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                rowDivider
                simulationDetails(pool)
            }
        }
    }

    private func poolRow(name: String, goal: String?, summary: String,
                         needsReview: Bool, expanded: Bool) -> some View {
        HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 3) {
                Text(name).font(.system(size: 12, weight: .medium)).lineLimit(2)
                Text(goal ?? "Scan goal unrecorded")
                    .font(.caption).foregroundStyle(.secondary)
                    .lineLimit(expanded ? nil : 2)
                Text(summary)
                    .font(.caption).foregroundStyle(needsReview ? amber : Color.secondary)
            }
            .multilineTextAlignment(.leading)
            Spacer(minLength: 4)
            statusPill("idle", title: "Pool")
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
        LazyVStack(alignment: .leading, spacing: 0) {
            ForEach(simulations) { simulation in
                simulationItem(simulation, project: project)
                    .overlay(alignment: .top) {
                        if simulation.id != simulations.first?.id { rowDivider }
                    }
            }
        }
        .background(panelFill, in: RoundedRectangle(cornerRadius: 8))
    }

    private func simulationItem(_ simulation: ProjectSimulation, project: ProjectSnapshot) -> some View {
        let expanded = expandedSimulation == simulation.uid
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                expandedSimulation = expanded ? nil : simulation.uid
                reviewingSimulation = nil
                reviewingPool = nil
            } label: {
                simulationRow(simulation, expanded: expanded)
            }
            .buttonStyle(.plain)
            .accessibilityValue(expanded ? "Expanded" : "Collapsed")
            if expanded {
                simulationDetails(simulation)
                if !isDemo, let database = project.databasePath, let version = simulation.reviewVersion {
                    simulationReviewActions(simulation, project: project, database: database, version: version)
                }
            }
        }
    }

    private func simulationRow(_ simulation: ProjectSimulation, expanded: Bool) -> some View {
        let recordedStatus = simulation.status.trimmingCharacters(in: .whitespacesAndNewlines)
        let usesRecordedStatus = simulation.state == "attention" || simulation.state == "other"
        let title: String? = if simulation.disposition != nil {
            "Dismissed"
        } else if simulation.staleActivity == true {
            "Stale status"
        } else if recordedStatus.lowercased().hasPrefix("walltime_stopped") ||
                    recordedStatus.lowercased() == "stopped_walltime_limit" {
            "Stopped · wall time"
        } else if recordedStatus.lowercased() == "started_then_stopped_before_f3d" {
            "Stopped · before f3d"
        } else if usesRecordedStatus && !recordedStatus.isEmpty {
            recordedStatus.replacingOccurrences(of: "_", with: " ").capitalized
        } else {
            nil
        }
        let badgeState = simulation.disposition != nil ? "dismissed" :
            (simulation.staleActivity == true ? "attention" : simulation.state)
        return HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 3) {
                Text(simulation.name).font(.system(size: 12, weight: .medium)).lineLimit(1)
                    .help(simulation.name)
                if let kind = simulation.kind {
                    Text(kind).font(.caption2).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 4)
            statusPill(badgeState, title: title)
                .lineLimit(1)
                .frame(maxWidth: 112, alignment: .trailing)
                .help("Recorded status · \(recordedStatus.isEmpty ? "Unknown" : recordedStatus)")
            projectChevron(expanded)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .frame(height: Self.simulationRowHeight)
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }

    private func simulationDetails(_ simulation: ProjectSimulation) -> some View {
        let details = simulation.details
        let status = simulation.status.trimmingCharacters(in: .whitespacesAndNewlines)
        return VStack(alignment: .leading, spacing: 7) {
            Text(simulation.name).font(.caption).textSelection(.enabled)
            detailLine("Recorded status", status.isEmpty ? "Unknown" : status)
            if let decision = simulation.reviewDecision { detailLine("Review decision", decision) }
            if let note = simulation.reviewNote, !note.isEmpty { detailLine("Review note", note) }
            if let machine = details?.machine { detailLine("Machine", machine) }
            if let job = details?.jobId { detailLine("Recorded job ID", job) }
            if let path = details?.runPath { pathLine("Run path", path) }
            if let date = displayDate(details?.observedAt, includeTime: true) { detailLine("Last status observation", date) }
            if let date = displayDate(details?.updatedAt, includeTime: true) { detailLine("Record updated", date) }
            if let scientificStatus = details?.scientificStatus { detailLine("Scientific status", scientificStatus) }
            if let state = details?.archiveState, let badge = ArchiveBadge(rawValue: state) {
                detailLine("Archive", badge == .unarchived ? "No archive recorded" : badge.title)
            }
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
            sectionTitle("Storage by machine")
            if snapshot.machines.isEmpty {
                Text("No machine storage records are available.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(12)
            }
            ForEach(snapshot.machines) { machine in
                machineCard(machine)
            }
            archiveQueueLink.frame(maxWidth: .infinity, alignment: .trailing)
        }
    }

    private func archiveDetails(_ machine: MachineSnapshot) -> some View {
        let archives = (machine.storage ?? []).filter { $0.kind == "archive" }.sorted {
            let first = $0.observedAt ?? ""
            let second = $1.observedAt ?? ""
            if first != second { return first > second }
            return $0.name.localizedStandardCompare($1.name) == .orderedAscending
        }
        let simulations = archives.filter(\.isArchivedSimulation)
        let other = archives.filter { !$0.isArchivedSimulation }
        let quotas = archiveQuotas(machine)
        return VStack(alignment: .leading, spacing: 8) {
            if let size = machine.knownArchiveBytes, let measured = machine.measuredArchives {
                Text("\(bytes(size)) measured across \(measured.formatted()) of \(machine.archivedRuns.formatted()) archive records")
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
                Text("No archived simulations recorded.").font(.callout).foregroundStyle(.secondary)
            } else {
                sectionTitle("Archived simulations")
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
                        if let path = archive.archivePath { pathLine("Archive location", path) }
                        if let size = archive.sizeBytes { detailLine("Measured archive size", bytes(size)) }
                        if let note = archive.note, note != "Archive recorded" {
                            Text(note).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    .padding(.top, 7)
                } label: {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(archive.name).font(.system(size: 12, weight: .medium)).lineLimit(2)
                        let details = [archive.archiveKindLabel, displayDate(archive.observedAt)].compactMap { $0 }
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

    @ViewBuilder
    private func detailContent(_ detail: Detail, in snapshot: Snapshot) -> some View {
        switch detail {
        case .machine(let id):
            if let machine = snapshot.machines.first(where: { $0.id == id }) {
                HStack {
                    Text(machine.name).font(.title2.weight(.semibold))
                    quotaRefreshButton(machine)
                    Spacer()
                    archiveQueueLink
                }
                machineDetails(machine)
                storageRecords(machine)
            } else {
                Text("This machine is no longer in the snapshot.").foregroundStyle(.secondary)
            }
        case .archiveQueue:
            archiveQueueView(snapshot)
        case .remoteSync:
            if let batch = statusSync.batch {
                Text("Remote sync details").font(.title2.weight(.semibold))
                ForEach(batch.targets) { target in
                    if let result = batch.results[target.id] {
                        VStack(alignment: .leading, spacing: 8) {
                            sectionTitle(target.projectName)
                            statusSyncResult(result, projectUID: target.projectUID, source: target.source,
                                             canConnect: !batch.isRunning)
                        }
                        .padding(12)
                        .background(panelFill, in: RoundedRectangle(cornerRadius: 10))
                    } else if statusSync.operations[target.projectUID] == target.source {
                        VStack(alignment: .leading, spacing: 8) {
                            sectionTitle(target.projectName)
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
        let sources = StatusSyncSource.allCases.filter { project.supportsSyncSource($0) }
        if statusSync.operations[project.uid] != nil {
            ProgressView().controlSize(.small).padding(.trailing, 11)
                .accessibilityLabel("Checking project status")
        } else if !sources.isEmpty {
            Menu {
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
            .disabled(statusCheckRunning(project))
            .help("Check project status")
            .accessibilityLabel("Check status for \(project.name)")
        }
    }

    private func statusSyncResult(_ result: StatusSyncResult, projectUID: String, source: StatusSyncSource,
                                  canConnect: Bool) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(source.resultTitle).fontWeight(.medium)
                Spacer(minLength: 0)
                if result.state == "connect_required" {
                    Button("Connect…") {
                        connectForStatusSync(projectUID: projectUID, source: source, result: result)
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
            if let changes = result.changes, !changes.isEmpty {
                DisclosureGroup("\(changes.count) saved status changes") {
                    VStack(alignment: .leading, spacing: 5) {
                        ForEach(changes) { change in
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
        if let applied = result.applied, let recorded = result.recorded, recorded > 0 {
            counts += ["\(applied) changed", "\(recorded) observations saved"]
        } else if let checked = result.checked, checked > 0 {
            counts.append("\(checked) checked")
        }
        if let unverified = result.unverified, unverified > 0 {
            counts.append("\(unverified) unverified")
        } else if let skipped = result.skipped, skipped > 0 {
            counts.append("\(skipped) skipped")
        }
        return counts.isEmpty ? nil : counts.joined(separator: " · ")
    }

    private func connectForStatusSync(projectUID: String, source: StatusSyncSource, result: StatusSyncResult) {
        guard let login = remoteQuotas.openLogin(machineID: source.machineID, sshHost: result.sshHost,
                                                connectArgs: result.connectArgs) else { return }
        let message = login.opened
            ? "Finish signing in, then retry the check."
            : "Open Terminal and run \(login.command), then retry the check."
        statusSync.updateConnectionMessage(
            projectUID: projectUID, source: source,
            message: source == .polaris ? message : "\(message) Renew your NERSC SSH certificate with sshproxy if needed."
        )
    }

    private func counter(_ name: String, _ value: Int, icon: String, color: Color, filter target: ProjectFilter) -> some View {
        let selected = filter == target
        return Button {
            filter = selected ? .all : target
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 5) {
                    Image(systemName: icon).foregroundStyle(color)
                    Text(name).foregroundStyle(.secondary)
                }
                .font(.system(size: 11, weight: .medium))
                .lineLimit(1)
                Text(value.formatted())
                    .font(.system(size: 25, weight: .semibold, design: .rounded))
                    .monospacedDigit()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 9)
            .padding(.vertical, 8)
            .background(color.opacity(selected ? 0.18 : 0.085), in: RoundedRectangle(cornerRadius: 10))
            .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(color.opacity(selected ? 0.5 : 0), lineWidth: 1))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(name) projects")
        .accessibilityValue(value.formatted())
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private func projectRow(_ project: ProjectSnapshot, alerts: [SnapshotAlert],
                             expanded: Bool, needsReview: Bool) -> some View {
        HStack(spacing: 8) {
            if needsReview {
                Image(systemName: "exclamationmark.circle.fill")
                    .font(.system(size: 13))
                    .foregroundStyle(amber)
                    .accessibilityLabel("Needs attention")
            }
            VStack(alignment: .leading, spacing: 3) {
                Text(project.name)
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(2)
                    .multilineTextAlignment(.leading)
                Text(activity(project))
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                if needsReview, let reason = projectReviewSummary(project, alerts: alerts) {
                    Text(reason)
                        .font(.system(size: 11))
                        .foregroundStyle(amber)
                        .lineLimit(2)
                        .multilineTextAlignment(.leading)
                }
            }
            Spacer(minLength: 4)
            statusPill(displayedStatus(project))
            projectChevron(expanded)
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 8)
        .contentShape(Rectangle())
    }

    private func projectReviewSummary(_ project: ProjectSnapshot, alerts: [SnapshotAlert]) -> String? {
        var reasons: [String] = []
        if let stale = project.stale, stale > 0 {
            reasons.append("\(stale.formatted()) stale \(project.countKind ?? "records")")
        }
        if let count = project.attention, count > 0 {
            reasons.append("\(count.formatted()) to review")
        }
        if let results = statusSync.results[project.uid] {
            for source in StatusSyncSource.allCases {
                guard project.supportsSyncSource(source), let result = results[source], result.needsReview else { continue }
                if result.state == "connect_required" {
                    reasons.append("\(source.machineName) sign-in needed")
                } else if (project.stale ?? 0) == 0, let count = result.unverified ?? result.skipped, count > 0 {
                    reasons.append("\(source.machineName) · \(count.formatted()) unverified")
                } else if reasons.isEmpty {
                    reasons.append("\(source.machineName) check needs review")
                }
            }
        }
        return reasons.isEmpty ? (alerts.first?.detail ?? project.message) : reasons.joined(separator: " · ")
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
        let recorded = "\(machine.archivedRuns.formatted()) recorded"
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
            detailLine("Archive entries", machine.archivedRuns.formatted())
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
        let records = (machine.storage ?? []).filter { $0.kind == storageFilter.rawValue }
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
            if record.kind != "remote", let path = record.archivePath { storagePath(path) }
            if let size = record.sizeBytes {
                Text([bytes(size), displayDate(record.observedAt)].compactMap { $0 }.joined(separator: " · "))
                    .font(.caption)
            } else if let date = displayDate(record.observedAt) {
                Text(date).font(.caption)
            }
            if let note = record.kind == "remote" ? nil : record.note {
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
        let icon = Image(systemName: badge.symbol)
            .font(.system(size: 13))
            .foregroundStyle(archiveColor(badge))
            .frame(width: 18, height: 18)
            .contentShape(Rectangle())

        return Group {
            if stored == .archived && !flagged {
                icon.help(record.archiveDetail ?? badge.title)
                    .accessibilityLabel(badge.title)
            } else {
                Button {
                    setArchiveFlag(!flagged, entry: entry)
                } label: {
                    icon
                }
                .buttonStyle(.plain)
                .help([badge.title, record.archiveDetail, action].compactMap { $0 }.joined(separator: "\n"))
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
        let entries = archiveQueue.entries
        let runs = Dictionary(uniqueKeysWithValues: snapshot.machines.flatMap { machine in
            (machine.storage ?? []).filter { $0.kind == "remote" }.map { record in
                (ArchiveQueueEntry(machineID: machine.id, machineName: machine.name,
                                   path: record.path, name: record.name).id, record)
            }
        })
        let gxPaths = entries.compactMap { entry -> String? in
            guard let run = runs[entry.id], run.archivePlanEligible == true, run.archiveState != "archived" else {
                return nil
            }
            return entry.path
        }
        return VStack(alignment: .leading, spacing: 9) {
            Text("Archive queue").font(.title2.weight(.semibold))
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

    private func displayedStatus(_ project: ProjectSnapshot) -> String {
        switch filter {
        case .running where (project.running ?? 0) > 0: "running"
        case .pending where (project.pending ?? 0) > 0: "pending"
        default: project.state
        }
    }

    private func activity(_ project: ProjectSnapshot) -> String {
        var counts: [String] = []
        if filter != .pending, let running = project.running, running > 0 {
            counts.append("\(running.formatted()) running")
        }
        if filter != .running, let pending = project.pending, pending > 0 {
            counts.append("\(pending.formatted()) pending")
        }
        if let successful = project.successful, successful > 0 { counts.append("\(successful.formatted()) successful") }
        if let dismissed = project.dismissed, dismissed > 0 { counts.append("\(dismissed.formatted()) dismissed") }
        if project.successful == nil, project.state == "completed", let completed = project.completed, completed > 0 {
            counts.append("\(completed.formatted()) completed")
        }
        let parts = filter.focusesActivity ? counts + project.machines : project.machines + counts
        if parts.isEmpty {
            if project.state == "unavailable" { return "Project records unavailable" }
            if let completed = project.completed, completed > 0 { return "\(completed) completed" }
            return "Activity unrecorded"
        }
        return parts.joined(separator: " · ")
    }

    private func statusPill(_ state: String, title: String? = nil) -> some View {
        let label: String
        let color: Color
        switch state {
        case "running": (label, color) = ("Running", accent)
        case "pending": (label, color) = ("Pending", blue)
        case "completed": (label, color) = ("Completed", accent)
        case "dismissed": (label, color) = ("Dismissed", Color.secondary)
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

    private var expandedProjectFill: Color {
        scheme == .dark ? Color(red: 0.97, green: 0.94, blue: 0.87).opacity(0.11) :
            Color(red: 1, green: 0.99, blue: 0.96)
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
