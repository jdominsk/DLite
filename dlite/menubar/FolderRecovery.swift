import SwiftUI

private typealias FolderState<Value> = SwiftUI.State<Value>

struct FolderRequest: Encodable, Sendable {
    var ids: [String]?
    var decision: String?
    var machine: String?
    var id: String?
    var token: String?
    var projectUid: String?
}

struct FolderCatalog: Decodable, Sendable {
    struct Source: Decodable, Sendable {
        let machine: String
        let owner: String
        let checkedAt: String
        let completeAt: String?
        let message: String

        var account: String { "\(machine.capitalized) · \(owner)" }
    }

    struct Candidate: Decodable, Identifiable, Hashable, Sendable {
        let id: String
        let machine: String
        let owner: String
        let path: String
        let source: String
        let jobIds: [String]
        let state: String
        let firstSeenAt: String?
        let lastSeenAt: String?

        var evidence: String {
            switch source {
            case "pbs_workdir": "PBS submission directory"
            case "pbs_output_paths": "Matching PBS output and error paths"
            case "slurm_workdir": "Slurm working directory"
            default: source
            }
        }
    }

    struct Job: Decodable, Identifiable, Sendable {
        let id: String
        let machine: String
        let jobId: String
        let jobName: String?
        let endedAt: String?
        let owner: String
        let state: String
        let startedAt: String
        let path: String?
    }

    struct Project: Decodable, Sendable {
        let uid: String
        let name: String

        var label: String { name == uid ? name : "\(name) (\(uid))" }
    }

    let machines: [String]
    let sources: [Source]
    let folders: [Candidate]
    let projects: [Project]
    let jobs: [Job]

    var foldersToReview: [Candidate] {
        folders.filter { ["new", "seen", "later"].contains($0.state) }
    }
}

struct FolderPreview: Decodable, Identifiable, Sendable {
    let id: String
    let machine: String
    let owner: String
    let projectUid: String?
    let token: String?
    let additions: [String]
    let existing: [String]
    let links: [String]
    let issues: [String]

    func matches(_ folder: FolderCatalog.Candidate) -> Bool {
        id == folder.id && machine == folder.machine && owner == folder.owner
    }
}

struct FolderReviewView: View {
    @ObservedObject var store: StatusSyncStore
    let date: (String?) -> String?
    @FolderState private var selected = Set<String>()
    @FolderState private var previews: [FolderPreview] = []
    @FolderState private var progress: String?
    @FolderState private var message: String?
    @FolderState private var error: String?
    @FolderState private var visible = false

    private var catalog: FolderCatalog? { store.folderCatalog }
    private var candidates: [FolderCatalog.Candidate] { catalog?.foldersToReview ?? [] }
    private var actionIDs: [String] { candidates.count == 1 ? candidates.map(\.id) : selected.sorted() }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("Review folders").font(.title2.weight(.semibold))
                Spacer()
                Menu("Check history") {
                    ForEach(catalog?.machines ?? [], id: \.self) { machine in
                        Button(machine.capitalized) { load(machine: machine) }
                    }
                }
                .fixedSize()
                .disabled(catalog?.machines.isEmpty != false || store.batch?.isRunning == true || !store.operations.isEmpty)
                .help("Choose a site to check your job history without inspecting folders.")
            }
            if let message, !message.isEmpty { Text(message) }
            ForEach(catalog?.sources ?? [], id: \.machine) { source in
                if !source.message.isEmpty {
                    Text("\(source.account) · \(source.message)").foregroundStyle(.secondary)
                }
            }
            if let error {
                Label(error, systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.orange).textSelection(.enabled)
                Button("Reload local list") { load() }
            }
            if progress != nil || store.folderActionInProgress {
                HStack {
                    ProgressView().controlSize(.small)
                    Text(progress ?? "Updating folders…")
                }
            }
            if !candidates.isEmpty {
                Text("Folders without a matching simulation or pool").foregroundStyle(.secondary)
                ForEach(candidates) { folder in
                    folderRow(folder)
                }
                HStack {
                    Button(candidates.count == 1 ? "Inspect folder" : "Inspect selected") { inspect() }
                        .help("Read metadata in the selected folders and preview changes.")
                    Button("Later") { review("later") }
                    Button("Ignore") { review("ignore") }
                }
                .disabled(actionIDs.isEmpty)
            } else if progress == nil && !store.folderActionInProgress && error == nil {
                Text(catalog?.sources.isEmpty == false ? "No folders to review." : "Check a site's history to find folders.")
                    .foregroundStyle(.secondary)
            }
            Divider()
            history
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .font(.caption)
        .controlSize(.small)
        .disabled(progress != nil || store.folderActionInProgress)
        .onAppear {
            visible = true
            load()
        }
        .onDisappear { visible = false }
        .onChange(of: candidates) { previous, current in
            // Polls can bring new evidence while a preview is open.
            let unchanged = Set(Set(previous).intersection(current).map(\.id))
            selected.formIntersection(unchanged)
            previews.removeAll { !unchanged.contains($0.id) }
        }
    }

    private func folderRow(_ folder: FolderCatalog.Candidate) -> some View {
        let name = (folder.path as NSString).lastPathComponent
        let count = folder.jobIds.count
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                if candidates.count > 1 {
                    Toggle(isOn: Binding(get: { selected.contains(folder.id) }, set: { checked in
                        if checked {
                            selected.insert(folder.id)
                        } else {
                            selected.remove(folder.id)
                            previews.removeAll { $0.id == folder.id }
                        }
                    })) { Text(name) }
                    .toggleStyle(.checkbox)
                } else {
                    Label(name, systemImage: "folder")
                }
                Spacer(minLength: 4)
                if folder.state == "later" { Text("Later").font(.caption).foregroundStyle(.secondary) }
            }
            .font(.callout.weight(.medium))
            .help(folder.path)
            DisclosureGroup {
                VStack(alignment: .leading, spacing: 4) {
                    Text(folder.path).font(.system(.caption, design: .monospaced))
                    Text(folder.evidence)
                    ForEach(folder.jobIds.indices, id: \.self) { index in
                        Text(folder.jobIds[index])
                    }
                    if let first = date(folder.firstSeenAt), let last = date(folder.lastSeenAt), first != last {
                        Text("Starts · \(first) – \(last)")
                    }
                }
                .textSelection(.enabled)
            } label: {
                let jobs = count == 1 ? "1 launch" : "\(count.formatted()) launches"
                let summary = "\(folder.machine.capitalized) · \(folder.owner) · \(jobs)"
                Text(date(folder.lastSeenAt).map { "\(summary) · \($0)" } ?? summary)
                    .foregroundStyle(.secondary)
            }
            if let preview = previews.first(where: { $0.matches(folder) }) {
                FolderChanges(preview: preview, projects: catalog?.projects ?? []) { token, project in
                    confirm(folder.id, token: token, project: project)
                }
                .id(preview.token)
            }
        }
        .padding(.vertical, 4)
    }

    private var history: some View {
        let jobs = catalog?.jobs ?? []
        return DisclosureGroup("Job history (\(jobs.count.formatted()))") {
            LazyVStack(alignment: .leading, spacing: 6) {
                ForEach(catalog?.sources ?? [], id: \.machine) { source in
                    Text("\(source.account) · Checked \(date(source.checkedAt) ?? source.checkedAt)")
                        .foregroundStyle(.secondary)
                    if source.checkedAt != source.completeAt, let complete = date(source.completeAt) {
                        Text("Last complete check · \(complete)").foregroundStyle(.secondary)
                    }
                }
                ForEach(jobs) { job in
                    Divider()
                    Text("\(job.machine.capitalized) · \(job.owner) · \(job.jobId) · \(job.state)")
                        .fontWeight(.semibold)
                    if let name = job.jobName, !name.isEmpty { Text(name) }
                    Text("Started · \(date(job.startedAt) ?? job.startedAt)")
                    if let ended = date(job.endedAt) { Text("Ended · \(ended)") }
                    Text(job.path ?? "No submission path recorded").foregroundStyle(.secondary)
                }
            }
            .textSelection(.enabled)
        }
    }

    private func perform(_ label: String, operation: @escaping @MainActor () async throws -> Void) {
        guard progress == nil else { return }
        progress = label
        error = nil
        message = nil
        Task {
            defer { progress = nil }
            do { try await operation() }
            catch { self.error = error.localizedDescription }
        }
    }

    private func load(machine: String? = nil) {
        perform(machine.map { "Checking \($0.capitalized) history…" } ?? "Reading local suggestions…") {
            let list: FolderCatalog
            if let machine {
                list = try await store.loadFolders("folder-discover", FolderRequest(machine: machine))
                if let source = list.sources.first(where: { $0.machine == machine }), source.message.isEmpty {
                    message = "Checked \(machine.capitalized) history for \(source.owner)."
                }
            } else {
                list = try await store.loadFolders()
            }
            let ids = list.folders.filter { $0.state == "new" }.map(\.id)
            if visible && !ids.isEmpty && !store.folderActionInProgress {
                try await store.loadFolders("folder-review", FolderRequest(ids: ids, decision: "seen"))
            }
        }
    }

    private func review(_ decision: String) {
        let ids = actionIDs
        perform("Saving review…") {
            try await store.loadFolders("folder-review", FolderRequest(ids: ids, decision: decision))
            previews.removeAll { ids.contains($0.id) }
            selected.removeAll()
        }
    }

    private func inspect() {
        let ids = actionIDs
        let requested = Set(candidates.filter { ids.contains($0.id) })
        perform("Inspecting selected folders…") {
            previews.removeAll()
            let results = try await store.inspectFolders(ids)
            let byID = Dictionary(grouping: results, by: \.id)
            previews = ids.compactMap { id in
                guard actionIDs.contains(id), let matches = byID[id], matches.count == 1,
                      let folder = candidates.first(where: { $0.id == id }), requested.contains(folder),
                      matches[0].matches(folder) else { return nil }
                return matches[0]
            }
            if previews.count < ids.count { message = "Some folders could not be uniquely verified. Reload the list and inspect again." }
        }
    }

    private func confirm(_ id: String, token: String, project: String) {
        perform("Recording approved changes…") {
            previews.removeAll { $0.id == id }
            message = try await store.applyFolder(id, token: token, project: project)
            selected.remove(id)
            try await store.loadFolders()
        }
    }
}

private struct FolderChanges: View {
    let preview: FolderPreview
    let projects: [FolderCatalog.Project]
    let apply: (String, String) -> Void
    @FolderState private var chosen = ""

    var body: some View {
        Divider()
        details("Already recorded · unchanged", preview.existing)
        details("Records to add with unknown status", preview.additions)
        details("Links to add", preview.links)
        details("Unresolved", preview.issues)
        if let token = preview.token, !token.isEmpty, !preview.additions.isEmpty || !preview.links.isEmpty {
            let uid = preview.projectUid ?? chosen
            let project = projects.first { $0.uid == uid }
            if let verified = preview.projectUid {
                Text(project.map { "Project · \($0.label)" } ?? "Project \(verified) is unavailable.")
            } else if projects.isEmpty {
                Text("Register a project before confirming recovery.")
            } else {
                Picker("Project", selection: $chosen) {
                    Text("Choose a registered project").tag("")
                    ForEach(projects, id: \.uid) { Text($0.label).tag($0.uid) }
                }
            }
            Button("Confirm recovery") { apply(token, uid) }
                .help("Add the approved records for \(preview.owner) on \(preview.machine.capitalized).")
                .disabled(project == nil || uid.isEmpty)
        }
    }

    @ViewBuilder
    private func details(_ title: String, _ items: [String]) -> some View {
        if !items.isEmpty {
            Text("\(title) (\(items.count.formatted()))").fontWeight(.semibold)
            ForEach(items.indices, id: \.self) { index in
                Text(items[index]).textSelection(.enabled)
            }
        }
    }
}
