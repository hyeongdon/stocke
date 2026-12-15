import WidgetKit
import SwiftUI

struct WidgetSummary: Decodable {
    let positionCount: Int
    let evaluationAmount: Int
    let unrealizedPnl: Int
    let unrealizedPnlRate: Double
    let autoTradeEnabled: Bool
    let mockMode: Bool
    let recentMessage: String
    let timestamp: String

    enum CodingKeys: String, CodingKey {
        case positionCount = "position_count"
        case evaluationAmount = "evaluation_amount"
        case unrealizedPnl = "unrealized_pnl"
        case unrealizedPnlRate = "unrealized_pnl_rate"
        case autoTradeEnabled = "auto_trade_enabled"
        case mockMode = "mock_mode"
        case recentMessage = "recent_message"
        case timestamp
    }

    static let placeholder = WidgetSummary(
        positionCount: 0,
        evaluationAmount: 0,
        unrealizedPnl: 0,
        unrealizedPnlRate: 0,
        autoTradeEnabled: false,
        mockMode: true,
        recentMessage: "위젯 정보를 불러오는 중",
        timestamp: ""
    )
}

struct StockeEntry: TimelineEntry {
    let date: Date
    let summary: WidgetSummary
    let errorMessage: String?
}

struct WidgetConfigurationStore {
    static let appGroup = "group.com.stocke.widget"
    static let defaults = UserDefaults(suiteName: appGroup)!

    static var serverURL: String {
        defaults.string(forKey: "serverURL")?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? ""
    }

    static var token: String {
        defaults.string(forKey: "widgetToken")?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }
}

struct StockeProvider: TimelineProvider {
    func placeholder(in context: Context) -> StockeEntry {
        StockeEntry(date: Date(), summary: .placeholder, errorMessage: nil)
    }

    func getSnapshot(in context: Context, completion: @escaping (StockeEntry) -> Void) {
        load { entry in completion(entry) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<StockeEntry>) -> Void) {
        load { entry in
            let next = Calendar.current.date(byAdding: .minute, value: 15, to: Date()) ?? Date().addingTimeInterval(900)
            completion(Timeline(entries: [entry], policy: .after(next)))
        }
    }

    private func load(completion: @escaping (StockeEntry) -> Void) {
        guard !WidgetConfigurationStore.serverURL.isEmpty,
              !WidgetConfigurationStore.token.isEmpty,
              let baseURL = URL(string: WidgetConfigurationStore.serverURL),
              let url = URL(string: "/api/widget-summary", relativeTo: baseURL) else {
            completion(StockeEntry(
                date: Date(),
                summary: .placeholder,
                errorMessage: "Stocke 앱에서 서버 주소와 위젯 토큰을 설정하세요."
            ))
            return
        }

        var request = URLRequest(url: url)
        request.timeoutInterval = 12
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("Bearer \(WidgetConfigurationStore.token)", forHTTPHeaderField: "Authorization")

        URLSession.shared.dataTask(with: request) { data, response, error in
            if let error {
                completion(StockeEntry(date: Date(), summary: .placeholder, errorMessage: error.localizedDescription))
                return
            }
            guard let http = response as? HTTPURLResponse,
                  http.statusCode == 200,
                  let data,
                  let summary = try? JSONDecoder().decode(WidgetSummary.self, from: data) else {
                completion(StockeEntry(date: Date(), summary: .placeholder, errorMessage: "요약 정보를 불러오지 못했습니다."))
                return
            }
            completion(StockeEntry(date: Date(), summary: summary, errorMessage: nil))
        }.resume()
    }
}

struct StockeWidgetView: View {
    var entry: StockeEntry
    @Environment(\.widgetFamily) var family

    private var koreanWon: String {
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "ko_KR")
        formatter.numberStyle = .currency
        formatter.currencySymbol = "₩"
        formatter.maximumFractionDigits = 0
        return formatter.string(from: NSNumber(value: entry.summary.evaluationAmount)) ?? "₩0"
    }

    private var pnlText: String {
        let sign = entry.summary.unrealizedPnl > 0 ? "+" : ""
        return "\(sign)\(entry.summary.unrealizedPnl.formatted(.number.locale(Locale(identifier: "ko_KR"))))원"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: family == .systemSmall ? 6 : 8) {
            HStack {
                Label(entry.summary.mockMode ? "모의" : "실전",
                      systemImage: entry.summary.autoTradeEnabled ? "bolt.fill" : "pause.circle.fill")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(entry.summary.autoTradeEnabled ? .green : .orange)
                Spacer()
                Text("\(entry.summary.positionCount)종목")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            if let errorMessage = entry.errorMessage {
                Text(errorMessage)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(family == .systemSmall ? 3 : 2)
            } else {
                Text(koreanWon)
                    .font(.title3.bold())
                    .minimumScaleFactor(0.75)

                Text(pnlText)
                    .font(.headline)
                    .foregroundStyle(entry.summary.unrealizedPnl >= 0 ? .green : .red)

                if family != .systemSmall {
                    Text(entry.summary.recentMessage.isEmpty ? "최근 활동 없음" : entry.summary.recentMessage)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }
            }
        }
        .padding()
    }
}

struct StockeWidget: Widget {
    let kind = "StockeWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: StockeProvider()) { entry in
            StockeWidgetView(entry: entry)
                .containerBackground(.fill.tertiary, for: .widget)
        }
        .configurationDisplayName("Stocke 요약")
        .description("평가금액, 손익, 보유 종목과 자동매매 상태")
        .supportedFamilies([.systemSmall, .systemMedium])
    }
}
