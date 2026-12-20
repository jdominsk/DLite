import Charts
import SwiftUI

private typealias UsageState<Value> = SwiftUI.State<Value>

struct AgentUsageReport: Decodable {
    struct Total: Decodable {
        let calls: Int
        let writes: Int?
        let bytes: Int
        let elapsedUs: Int
        let estimatedResponseTokens: Int
    }

    struct Day: Decodable {
        let date: String
        let estimatedResponseTokens: Int
    }

    struct Codex: Decodable {
        let enabled: Bool
        let since: String?
        let periods: [String: Int]?
        let comparison: [String: Int]?
        let message: String?
    }

    let total: Total?
    let codex: Codex?
    let sinceBytes: [String: Int]?
    let periods: [String: Total]?
    let daily: [Day]?
    let bytesPerToken: Double?
    let skipped: Int?
    let message: String?
}

private enum UsagePeriod: Int, CaseIterable {
    case today = 1, week = 7, month = 30, allTime = 0

    var title: String {
        switch self {
        case .today: "Today"
        case .week: "Last 7 days"
        case .month: "Last 30 days"
        case .allTime: "All time"
        }
    }

    var chartDays: Int { self == .today || self == .week ? 7 : 30 }
}

private struct DailyUsageChart: View {
    let days: [AgentUsageReport.Day]
    let period: UsagePeriod
    @UsageState private var selection: String?

    var body: some View {
        let selected = days.first { $0.date == selection }
        let dates = days.map(\.date)
        let highlighted = selected?.date ?? (period == .today ? dates.last : nil)
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("DLite estimates · \(period.chartDays) days")
                Spacer()
                if let selected {
                    Text("\(selected.date) · \(selected.estimatedResponseTokens.formatted())")
                        .monospacedDigit()
                }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            if days.contains(where: { $0.estimatedResponseTokens > 0 }) {
                Chart(days, id: \.date) { day in
                    BarMark(x: .value("Day", day.date),
                            y: .value("Estimated tokens", day.estimatedResponseTokens))
                        .cornerRadius(2)
                        .foregroundStyle(Color.accentColor)
                        .opacity(highlighted == nil || highlighted == day.date ? 1 : 0.35)
                        .accessibilityLabel(day.date)
                        .accessibilityValue("\(day.estimatedResponseTokens.formatted()) estimated tokens")
                }
                .chartXSelection(value: $selection)
                .chartXAxis {
                    AxisMarks { value in
                        if let date = value.as(String.self),
                           dates.count <= 7 || value.index == 0 || value.index == dates.count / 2 || value.index == dates.count - 1 {
                            AxisValueLabel(anchor: dates.count <= 7 ? .top :
                                (value.index == 0 ? .topLeading : date == dates.last ? .topTrailing : .top)) {
                                Text(String(date.suffix(5)))
                            }
                        }
                    }
                }
                .chartYAxis {
                    AxisMarks(position: .leading, values: .automatic(desiredCount: 3))
                }
                .frame(height: 90)
            } else {
                Text("No DLite output recorded in the last \(period.chartDays) days.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, minHeight: 58)
                    .background(.quaternary.opacity(0.35), in: RoundedRectangle(cornerRadius: 7))
            }
        }
    }
}

struct AgentUsageButton: View {
    let enabled: Bool?
    let refreshing: Bool
    @ObservedObject var store: StatusSyncStore
    @UsageState private var showing = false
    @UsageState private var report: AgentUsageReport?
    @UsageState private var failure: String?
    @UsageState private var refresh = 0
    @UsageState private var savingCodex = false
    @UsageState private var codexError: String?
    @UsageState private var period = UsagePeriod.today

    private var status: String {
        guard let enabled else { return "Unknown" }
        return enabled ? "On" : "Off"
    }

    var body: some View {
        Button { showing = true } label: {
            HStack(spacing: 4) {
                Image(systemName: enabled == nil ? "questionmark.circle.fill" :
                        (enabled == true ? "checkmark.circle.fill" : "circle"))
                    .foregroundStyle(enabled == nil ? Color.orange : (enabled == true ? .green : .secondary))
                Text("Token count").foregroundStyle(.secondary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help("DLite token counting is \(status.lowercased()). Show estimates and settings.")
        .accessibilityLabel("DLite token count")
        .accessibilityValue(status)
        .popover(isPresented: $showing, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("DLite token count").font(.headline)
                    Spacer()
                    Button("Done") { showing = false }.buttonStyle(.borderless)
                }
                if let enabled {
                    Toggle("Count DLite commands", isOn: Binding(
                        get: { enabled },
                        set: { store.setAgentUsage(enabled: $0) }
                    ))
                    .toggleStyle(.switch)
                    .disabled(refreshing || store.isSavingReview)
                } else {
                    Text("Counting status is unavailable. Refresh the dashboard to retry.")
                }
                Text("Saves the command name, time, output size and duration locally. Turning counting off keeps past totals.")
                    .font(.caption).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Divider()
                Picker("Period", selection: $period) {
                    ForEach(UsagePeriod.allCases, id: \.self) { item in
                        Text(item.title).tag(item)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                if let report, let days = report.daily,
                   let total = period == .allTime ? report.total : report.periods?[String(period.rawValue)] {
                    summary(total)
                    DailyUsageChart(days: Array(days.suffix(period.chartDays)), period: period)
                        .id(period)
                    if let codex = report.codex {
                        Divider()
                        codexComparison(codex, report: report)
                    }
                    if let skipped = report.skipped, skipped > 0 {
                        Text("Skipped \(skipped) invalid records.").foregroundStyle(.orange)
                    }
                    if let ratio = report.bytesPerToken {
                        Text("DLite output is estimated at \(ratio.formatted()) bytes per token. The comparison includes manual commands and all local Codex workspaces. It cannot attribute model use to a specific command.")
                            .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                } else if failure != nil || report != nil {
                    Text(failure ?? report?.message ?? "DLite could not read the usage totals.")
                        .foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
                } else {
                    ProgressView("Reading totals…")
                }
                Button("Refresh totals") { refresh += 1 }
                    .disabled(report == nil && failure == nil)
            }
            .font(.callout)
            .controlSize(.small)
            .padding(16)
            .frame(width: 390)
            .task(id: refresh) {
                report = nil
                failure = nil
                do {
                    let result = try await store.loadAgentUsage()
                    if !Task.isCancelled { report = result }
                } catch {
                    if !Task.isCancelled { failure = error.localizedDescription }
                }
            }
            .onChange(of: enabled) { _, _ in refresh += 1 }
        }
    }

    @ViewBuilder
    private func codexComparison(_ codex: AgentUsageReport.Codex, report: AgentUsageReport) -> some View {
        Toggle("Compare with local Codex usage", isOn: Binding(
            get: { codex.enabled },
            set: { value in
                savingCodex = true
                codexError = nil
                Task {
                    defer { savingCodex = false }
                    do {
                        let result = try await store.setCodexUsage(enabled: value)
                        if result.state == "applied" { refresh += 1 }
                        else { codexError = result.message }
                    } catch { codexError = error.localizedDescription }
                }
            }
        ))
        .toggleStyle(.switch)
        .disabled(savingCodex)
        if let problem = codexError ?? codex.message {
            Text(problem).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true)
        }
        let window = String(period.rawValue)
        if let tokens = codex.periods?[window] {
            LabeledContent("Codex tokens observed", value: tokens.formatted()).monospacedDigit()
        }
        if codex.enabled, enabled == true, let bytes = report.sinceBytes?[window], let ratio = report.bytesPerToken,
           let tokens = codex.comparison?[window], tokens > 0 {
            let fraction = Double(bytes) / ratio / Double(tokens)
            LabeledContent("DLite output / Codex tokens",
                           value: fraction.formatted(.percent.precision(.significantDigits(2))))
                .monospacedDigit()
        }
        if let since = codex.since, let date = ISO8601DateFormatter().date(from: since) {
            Text("Since \(date.formatted(date: .abbreviated, time: .shortened)). Each thread’s first positive reading sets its baseline. Later increases count on the day observed.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        } else {
            Text("Optional. Reads local thread counters only. Starts from a new baseline when enabled and never opens conversations.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }

    private func summary(_ total: AgentUsageReport.Total) -> some View {
        VStack(spacing: 5) {
            LabeledContent("Estimated DLite tokens", value: total.estimatedResponseTokens.formatted())
                .fontWeight(.semibold)
            LabeledContent("Read commands", value: total.calls.formatted())
            LabeledContent("Write commands", value: (total.writes ?? 0).formatted())
            LabeledContent("Response bytes", value: total.bytes.formatted())
            let commands = total.calls + (total.writes ?? 0)
            if commands > 0 {
                let ms = Double(total.elapsedUs) / Double(commands) / 1000
                LabeledContent("Mean command time", value: "\(ms.formatted(.number.precision(.fractionLength(2)))) ms")
            }
        }
        .monospacedDigit()
    }
}
