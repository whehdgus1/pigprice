=========================================================
돼지 도매가격 대시보드 - 무료 웹 링크(GitHub Pages) 배포 안내
=========================================================

* 중요 보안 원칙: 기존 PC 폴더의 [api_key.txt]는 절대 GitHub에 올리지 마세요!
  (이 압축 파일에는 실수 방지를 위해 api_key.txt가 아예 들어있지 않습니다.)

[전체 순서 4단계]
1. GitHub(github.com) 가입 후 새 저장소(New repository) 생성
   - Public 선택 (무료 GitHub Pages 사용)
   - Add a README file 체크 후 Create repository 클릭

2. 파일 업로드
   - 이 압축을 푼 [pigprice_web] 폴더 안의 파일들을 모두 선택해
     GitHub 저장소의 Add file > Upload files 화면에 끌어다 놓고 Commit changes
   - (.github 폴더가 안 보이면 나중에 GitHub 웹에서 직접 추가 가능)
   - 팁: 기존 PC에서 이미 수집한 data 폴더 안의 3개 파일
     (pig_prices.js, pig_prices.json, pig_prices_cache.json)을 같이 덮어써 올리면
     처음부터 과거 데이터가 바로 표시됩니다.

3. 인증키를 GitHub 금고(Secrets)에 등록
   - 저장소 상단 Settings > 왼쪽 Secrets and variables > Actions 클릭
   - New repository secret 클릭
   - Name: DATA_GO_KR_API_KEY
   - Secret: 기존 api_key.txt에 넣었던 일반 인증키(Decoding) 붙여넣기 > Add secret

4. 웹주소 켜기 + 첫 자동 실행
   - Settings > Pages > Source: Deploy from a branch / Branch: main / /(root) > Save
   - Actions > Update Pig Price Data > Run workflow > Run workflow 클릭
   - 몇 분 뒤 Settings > Pages 화면에 나타나는 주소(https://아이디.github.io/저장소명/)로 접속!

* 평일(월~금) 한국시간 18:30, 21:30에 자동으로 최신 돈가가 업데이트됩니다.
* 원천 데이터: 축산물품질평가원 축산물등급판정정보(OpenAPI) / 공공누리 제1유형(출처표시)
