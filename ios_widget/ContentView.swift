import SwiftUI

struct ContentView: View {
    @AppStorage("serverURL", store: .init(suiteName: "group.com.stocke.widget"))
    private var serverURL = ""

    @AppStorage("widgetToken", store: .init(suiteName: "group.com.stocke.widget"))
    private var widgetToken = ""

    @State private var status = ""

    var body: some View {
        NavigationStack {
            Form {
                Section("Stocke 서버") {
                    TextField("https://hyungdon.store", text: $serverURL)
                        .textInputAutocapitalization(.never)
                        .keyboardType(.URL)
                        .autocorrectionDisabled()
                    SecureField("STOCKE_WIDGET_TOKEN", text: $widgetToken)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                }

                Section {
                    Button("연결 확인") {
                        Task { await checkConnection() }
                    }
                    if !status.isEmpty {
                        Text(status)
                    }
                }
            }
            .navigationTitle("Stocke 위젯")
        }
    }

    private func checkConnection() async {
        guard var base = serverURL.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "/")),
              let url = URL(string: base + "/api/widget-summary"),
              !widgetToken.isEmpty else {
            status = "서버 주소와 토큰을 입력하세요."
            return
        }
        var request = URLRequest(url: url)
        request.setValue("Bearer \(widgetToken)", forHTTPHeaderField: "Authorization")
        do {
            let (_, response) = try await URLSession.shared.data(for: request)
            status = (response as? HTTPURLResponse)?.statusCode == 200
                ? "연결 성공"
                : "연결 실패"
        } catch {
            status = "연결 실패: \(error.localizedDescription)"
        }
    }
}
