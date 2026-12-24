import SwiftUI

struct JobTracking: Codable, Identifiable, Sendable {
    let machine: String
    let host: String
    let owner: String
    let state: String
    let message: String

    // The same login can arrive through both the quota host and a project SSH alias.
    var id: String { "\(owner)@\(machine)" }
    var label: String { "\(owner) on \(machine.capitalized)" }
}

@MainActor
final class JobTrackingStore: ObservableObject {
    @Published private(set) var accounts: [String: JobTracking] = [:]
    @Published private(set) var offers: [JobTracking] = []
    @Published private(set) var busy: Set<String> = []
    @Published private(set) var updateErrors: [String: String] = [:]
    @Published var message: String?

    private var prompted: Set<String> = []
    private var updated: Set<String> = []
    private let enabled: Bool
    private let perform: @Sendable (String, [String: String]) throws -> JobTracking

    init(enabled: Bool, perform: @escaping @Sendable (String, [String: String]) throws -> JobTracking) {
        self.enabled = enabled
        self.perform = perform
    }

    func receive(_ tracking: JobTracking?, requested: Bool = false) {
        guard enabled, let account = tracking, !busy.contains(account.id) else { return }
        guard account.state != "unavailable", !account.owner.isEmpty, !account.host.isEmpty else {
            if requested { message = account.message }
            return
        }
        // A second project can finish a check that started before the user's choice.
        if !requested, let prior = accounts[account.id] {
            if account.state == "offer" && prior.state != "offer" { return }
            if account.state == "update" && (prior.state == "later" || updated.contains(account.id)) { return }
        }
        accounts[account.id] = account
        if account.state != "update" { updateErrors[account.id] = nil }
        if account.state == "enabled" || account.state == "update" { offers.removeAll { $0.id == account.id } }
        if account.state == "update" {
            updated.insert(account.id)
            send("update", machine: account.machine, account: account, quiet: !requested)
        } else if account.state == "offer" || (requested && account.state == "later") {
            if requested || !prompted.contains(account.id) { offer(account) }
        } else if requested {
            message = account.message
        }
    }

    func offer(_ account: JobTracking) {
        guard enabled, !offers.contains(where: { $0.id == account.id }) else { return }
        prompted.insert(account.id)
        offers.append(account)
    }

    func send(_ action: String, machine: String, account: JobTracking? = nil, quiet: Bool = false) {
        let key = account?.id ?? machine
        guard enabled, busy.insert(key).inserted else { return }
        if !quiet { message = nil }
        let payload = account.map { ["machine": $0.machine, "host": $0.host, "owner": $0.owner] }
            ?? ["machine": machine]
        let perform = self.perform
        Task {
            defer { busy.remove(key) }
            do {
                let result = try await Task.detached(priority: .utility) {
                    try perform("tracking-" + action, payload)
                }.value
                guard result.state != "unavailable", result.machine == machine,
                      account == nil || result.id == key else {
                    if action == "update" { updateErrors[key] = result.message }
                    else { message = result.message }
                    return
                }
                if action == "check" {
                    receive(result, requested: true)
                } else {
                    updateErrors[key] = nil
                    accounts[key] = result
                    offers.removeAll { $0.id == key }
                    if !quiet && action != "later" { message = "\(result.label) · \(result.message)" }
                }
            } catch {
                if action == "update" { updateErrors[key] = error.localizedDescription }
                else { message = error.localizedDescription }
            }
        }
    }
}

struct JobTrackingIssues: View {
    @ObservedObject var store: JobTrackingStore

    var body: some View {
        ForEach(store.updateErrors.keys.sorted(), id: \.self) { id in
            if let account = store.accounts[id], let error = store.updateErrors[id] {
                HStack {
                    Label("Recorder update failed for \(account.label). \(error)", systemImage: "exclamationmark.circle")
                        .font(.caption)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("Retry") { store.send("update", machine: account.machine, account: account) }
                        .controlSize(.small)
                        .disabled(store.busy.contains(id))
                }
            }
        }
    }
}

struct JobTrackingBanner: View {
    @ObservedObject var store: JobTrackingStore

    var body: some View {
        if let account = store.offers.first {
            VStack(alignment: .leading, spacing: 5) {
                HStack {
                    Text("Enable job tracking on \(account.machine.capitalized)?").fontWeight(.semibold)
                    Spacer()
                    if store.busy.contains(account.id) {
                        ProgressView()
                    } else {
                        Button("Later") { store.send("later", machine: account.machine, account: account) }
                        Button("Enable") { store.send("enable", machine: account.machine, account: account) }
                            .buttonStyle(.borderedProminent)
                    }
                }
                Text("For \(account.owner), DLite will install its submission recorder, initialize the site database and keep the recorder updated with the app.")
                    .fixedSize(horizontal: false, vertical: true)
            }
            .font(.callout)
            .controlSize(.small)
            .padding(10)
            .background(Color.accentColor.opacity(0.08), in: RoundedRectangle(cornerRadius: 9))
            .padding(.horizontal, 20)
            .padding(.bottom, 8)
        }
        if let message = store.message {
            HStack {
                Text(message).fixedSize(horizontal: false, vertical: true)
                Spacer()
                Button { store.message = nil } label: { Image(systemName: "xmark") }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Dismiss job tracking message")
            }
            .font(.caption)
            .padding(.horizontal, 20)
            .padding(.bottom, 8)
        }
    }
}

struct JobTrackingMenu: View {
    @ObservedObject var store: JobTrackingStore
    let machines: [String]

    var body: some View {
        HStack(spacing: 6) {
            if !store.busy.isEmpty { ProgressView().controlSize(.small) }
            Menu("Job Tracking") {
                ForEach(machines, id: \.self) { site in
                    Button("Check \(site.capitalized)…") { store.send("check", machine: site) }
                }
                if !store.accounts.isEmpty {
                    Divider()
                    ForEach(store.accounts.values.sorted { $0.id < $1.id }) { account in
                        if account.state == "enabled" || account.state == "update" {
                            Button("Stop recorder updates for \(account.label)") {
                                store.send("disable", machine: account.machine, account: account)
                            }
                        } else {
                            Button("Enable for \(account.label)…") { store.offer(account) }
                        }
                    }
                }
            }
            .fixedSize()
            .controlSize(.small)
            .disabled(!store.busy.isEmpty)
        }
    }
}
