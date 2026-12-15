# Stocke iPhone 홈 화면 위젯

## 가장 간단한 방법: Scriptable

macOS나 Xcode 없이 iPhone에서 바로 사용할 수 있습니다.

1. iPhone에서 App Store의 **Scriptable** 앱 설치
2. Scriptable에서 새 스크립트 생성
3. `ScriptableWidget.js` 전체 내용을 붙여넣기
4. 스크립트를 한 번 실행
5. 서버 주소와 위젯 전용 토큰 입력 후 저장
6. iPhone 홈 화면을 편집하고 Widget 추가
7. Scriptable 위젯을 선택하고 스크립트를 `ScriptableWidget`으로 지정

위젯은 iOS 정책에 따라 보통 15분~수 시간 간격으로 갱신되며, 위젯을 누르면 대시보드로 이동합니다.
중형 위젯은 일봉 윈리엄 매수신호 종목을 최대 10개, 작은 위젯은 최대 3개까지 표시합니다.

이 폴더의 Swift 코드는 iPhone의 WidgetKit 홈 화면 위젯 MVP입니다.

## 서버 설정

Windows PowerShell에서 위젯 전용 토큰을 생성합니다.

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

생성된 값을 서버 `.env`에 추가합니다.

```text
STOCKE_WIDGET_TOKEN=생성된_토큰
```

서버를 재시작합니다.

```bat
server.bat restart
```

## Xcode 프로젝트 만들기

macOS에서 새 iOS 앱 프로젝트를 만든 뒤 아래 파일을 추가합니다.

1. Xcode에서 `File > New > App`으로 프로젝트 생성
2. 프로젝트 이름을 `StockeWidgetApp`으로 지정
3. `StockeWidgetApp.swift`와 `ContentView.swift`를 앱 타겟에 추가
4. `File > New > Target > Widget Extension`을 추가
5. Widget Extension 이름을 `StockeWidget`으로 지정
6. `StockeWidget.swift`와 `WidgetBundle.swift`를 Widget Extension 타겟에 추가
7. 두 타겟 모두에 App Groups Capability 추가
8. App Group 이름을 `group.com.stocke.widget`로 설정
9. 실제 Apple 개발팀과 번들 식별자를 등록

## 앱에서 위젯 등록

1. 앱을 iPhone에 설치
2. 서버 주소를 `https://hyungdon.store`로 입력
3. 생성한 `STOCKE_WIDGET_TOKEN`을 입력
4. `연결 확인` 성공 후 iPhone 홈 화면에서 위젯 추가
5. `Stocke 요약` 위젯을 추가

위젯은 15분 주기로 갱신되며, iOS가 정책상 갱신 시각을 조절할 수 있습니다.

## 배포

- 개발 확인: macOS Xcode로 iPhone에 직접 설치
- 일반 배포: TestFlight 또는 App Store
- 네이티브 위젯 확장은 별도 Apple 개발자 계정과 서명 설정이 필요합니다
