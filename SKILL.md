---
name: report-form-manager
description: "독립 보고서 양식·윤문 관리 스킬. 2계층 설정(user_config/backend_config)과 멀티 회사 Culture Layer(active_culture)를 지원하며, (1) im-not-ai 기반 호스트 LLM 윤문 오케스트레이션(prepare -> LLM -> polish)·국소 복원·5축/수치 보존 게이트, (2) 프로젝트별 도메인 기술용어 교정 학습·불확실 용어 검토 플래그, (3) 회사 양식(간섭 계층 L1~L4)과 문서분류를 합성한 --form-spec, 회차 렌더(build)·확정(finalize)과 Fail-Closed 발행 게이트, (4) 공개등급별 비공개정보 매트릭스에 따른 차단 구문 바꾸기와 완성본 보고를 제공한다."
license: MIT
metadata:
  version: "0.6.0"
  runtime: "Python 3.10+ stdlib only (zero external Python dependencies); build, finalize and export-check also run kami-ko, poppler-utils, LibreOffice and Microsoft Office"
  lineage: "2-tier config + multi-culture skeleton + host LLM orchestration over MIT-licensed im-not-ai core"
---

# report-form-manager

이 스킬은 하네스 중립 단일 진입점(Claude Code, Codex, Antigravity CLI, Hermes 공통)이다.

## 설정 2계층 구조
1. **사용자 공개 Knob (`configs/user_config.yaml` 추적 / `configs/user_config.local.yaml` Git 제외 우선 로드)**:
   - 사용자가 조절하는 항목은 정확히 4개다(미등록 키 입력 시 즉시 거부):
     - `active_preset`: `conservative` | `balanced` | `assertive` (정규식 티어 + 호스트 LLM 개입 강도 통합 제어)
     - `style_profile`: `bullet-concise` (개조식 보고서, C-2 불릿 보존) | `narrative` (서술형 논문·장문)
     - `active_culture`: `<company_slug>` (`culture/local/<slug>/` 로드) | `null` (또는 `none` → 도메인 특화 레이어 OFF)
     - `export_tools`: `kami_ko`, `libreoffice`, `powershell`의 경로와 검사 `timeout_s`. `kami_ko`가 없으면 이 스킬 옆의 `kami-ko`, 그다음 PATH에서 찾는다. 나머지는 값이 없으면 PATH에서 찾고, `none`이면 없는 것으로 본다
2. **백엔드·불변 계약 (`configs/backend_config.yaml` 추적)**:
   - `style_profiles`, `presets` (`deterministic_tiers` + `llm_intervention` + 변경률 임계값), `preservation`, `terminology`, `overlay`, `publish_gate`.

## 멀티 회사 Culture Layer (`culture/local/<company_slug>/`)
- `culture/schema/`와 `culture/templates/`만 Git 추적·반출한다.
- 회사는 폴더 하나다. 용어 사전·로고·윤문 규칙·표지 CSS는 공통 한 벌이고, 양식은 `forms/<양식>/form.json`에 공통과 다른 점만 적는다. 제출처나 분류가 다르다고 회사를 나누지 않는다.
- 실제 회사별 사명·로고·도메인 사전·발행 정책은 `.gitignore` 제외 경로인 `culture/local/<company_slug>/`에 격리 보관하며, 실제 회사명은 `configs/user_config.local.yaml`에만 기록한다.
- 미등록 신규 회사명을 `active_culture`에 기재하면 `culture/local/<slug>/` 뼈대를 자동 스캐폴딩하고 기존 등록 회사 목록을 경고 출력(오타 방지)하며, 실제 사명·로고가 채워지기 전에는 `form-spec`/`publish-check`를 Fail-Closed로 차단한다.

## 표준 3단계 호스트 LLM 윤문 루프
1. **앞단 준비 (`rfm.py prepare`)**:
   ```bash
   python3 -B scripts/rfm.py prepare --input source.md --out-dir _work/prep
   ```
   - `masked_source.md`, `mask_store.json`, `polish_brief.json`, `polish_brief.md` 생성(구조 블록 보호 마스킹 + `im-not-ai` 정량 진단·197종 어휘 힌트·`route_hint` + `active_preset`/`style_profile` 결합).
2. **호스트 에이전트(LLM) 윤문**:
   - 호스트 에이전트가 `_work/prep/polish_brief.md`와 `vendor/im_not_ai/references/{quick-rules.md,diagnosis-rules.md,roles/*.md}`를 읽고 `source.md`(또는 `masked_source.md`)를 윤문해 `candidate.md`를 작성한다.
3. **사후 검증·국소 복원·언마스킹 (`rfm.py polish --candidate-md`)**:
   ```bash
   python3 -B scripts/rfm.py polish --input source.md --candidate-md candidate.md --output polished.md --report polish_report.json --diff polish.diff
   ```
   - 회사 윤문 규칙(`culture/local/<slug>/company_polish_rules.json`)에 걸린 문장은 삭제·수정을 허용하고, 남으면 `unresolved_aborts`로 올려 발행을 막는다(설명 `culture/README.md`).
   - 윤문은 비공개정보를 보지 않는다. 공개등급이 정해지는 `build`에서 다룬다(아래 「비공개정보」).
   - 도메인 용어 사전(`confirmed` 자동 적용 / `uncertain` 원문 유지+플래그) → `im-not-ai` 국소 복원 3종 → 수치 보존·과변화(`max_change_rate_warn`/`abort`) 문단 롤백 → 5축 `verify_gates` 검증 → 구조 블록 바이트 복원.

## 양식 고르기와 공개등급 확인
1. `rfm.py forms list`로 회사의 양식, 계층(`layer`), 산출 형식(`outputs`), 문서별 값(`values`)을 본다.
2. 요청에 맞는 양식을 고른다. 공개등급(문서분류, `--classification`)은 사용자가 정한다. 이미 말했으면 그대로 쓰고 다시 묻지 않는다. 말하지 않았으면 내부용·대외비·외부 배포용 중에서 묻는다. 내부용이라고 가정하지 않는다. 둘이 정해지면 한 줄로 알린다. 예: `양식: 기본 보고서(report) · 공개등급: 내부용`.
3. `required`가 `true`인 값을 원고와 요청에서 찾아 `--set 키=값`으로 준다. 찾지 못한 값은 지어내지 않고 묻는다.

| 계층 | 간섭 범위 |
|---|---|
| L0 | 윤문만 한다. 회사를 켜지 않은 상태다 |
| L1 | L0 + 로고, 표지 문구와 회사 표지 CSS, 머리글·바닥글, 색 |
| L2 | L1 + 양식의 CSS, 편집 가능한 표, 표지 없는 첫 쪽 |
| L3 | L2 + 양식의 내용 틀에서 원고 작성, 용지 방향 |
| L4 | L3 + 표지·본문·Office 디자인 전체 교체 |

양식이 선언한 계층보다 넓게 간섭하면 거절한다.

| `--classification` | 쓰는 때 |
|---|---|
| `internal` | 내부용. 비공개정보 매트릭스를 읽지 않는다 |
| `confidential` | 대외비. 매트릭스의 `confidential` 칸을 적용한다 |
| `external` | 외부 배포용. 매트릭스의 `external` 칸을 적용한다. 사용자가 요청할 때만 `--mark-confidential`로 `CONFIDENTIAL` 바닥글을 넣는다 |

양식에서는 문서분류가 표지의 마지막 줄과 왼쪽 바닥글만 바꾼다. 문구는 `brand_profile.json`의 `classifications`에 있다. 표지 문구, 머리글·바닥글, CSS나 `--set` 값에 `CONFIDENTIAL`을 직접 적으면 거절하고, `--mark-confidential`을 준 때만 받는다. 문서 제목은 검사하지 않는다.

## 문서 만들기 (`build` → `finalize`)
호출한 프로젝트의 루트에서 이 스킬 폴더의 `scripts/rfm.py`를 절대 경로로 실행한다. 회차는 `temp/rfm-work/<원고 이름>/<번호>/`에, 확정한 문서만 `Generation_docs/`에 생긴다.

1. 윤문을 마치고 원고 옆에 `facts.json`(원고의 문장·수치·표를 옮긴 대조 자료)을 둔다. 형식은 `kami-ko`의 `references/facts.md`에 있다.
2. 위 절차로 양식과 공개등급을 정하고 한 줄로 알린 뒤 한 회차를 만든다.
   ```bash
   python3 -B <스킬 폴더>/scripts/rfm.py build polished.md --original source.md --polish-report polish_report.json \
     --form report --classification internal --set subtitle="부제"
   ```
   `blocks`가 있거나 문서를 고쳤으면 다시 `build`한다. 앞 회차는 바뀌지 않는다. 회차 폴더의 문서를 직접 고치지 않는다.
3. `finalize <회차> --subject <제목>`을 실행한다. 처음에는 쪽 그림을 본 기록이 없어 `review-missing`으로 막힌다.
4. 3번 결과의 `check.pages`에 있는 쪽 그림을 모두 직접 보고 회차의 `rfm/export_review.json`에 쪽마다 `ok`, `clipped`, `overlap` 중 하나를 적는다. `renderer`에는 같은 결과의 `check.renderer`를 옮긴다. `build`의 초안 그림은 LibreOffice가 그린 것이라 Word·PowerPoint의 최종 그림을 대신하지 못한다.
   ```json
   {"schema_version": 1, "reviewer": "<에이전트>", "renderer": "office", "pages": [{"page": 1, "verdict": "ok"}, {"page": 2, "verdict": "clipped", "note": "표 끝 행"}]}
   ```
5. 모두 `ok`면 `finalize`를 다시 실행한다. `package`가 정식 폴더다. 결함이 있으면 원고나 양식을 고쳐 2번부터 새 회차로 한다. 사용자가 간섭 없는 원본도 원하면 `--with-plain`을 준다. 윤문 전 원고를 `kami-ko`만으로 렌더한 결과가 `rfm/plain/`에 들어간다.
6. 문서와 함께 `pii` 보고를 사용자에게 알리고(아래 「비공개정보」), 승인받은 뒤 `publish-check`를 실행한다. 이 스킬은 문서를 다른 폴더로 복사하지 않는다. 복사는 호출한 프로젝트가 한다.

- 원고 머리에 `date`가 있으면 `author`도 있어야 하고 회사 양식이 필요하다. 아니면 DOCX에 날짜가 빠져 대조가 실패하므로 렌더 전에 멈춘다.
- `composer`가 있는 L4 양식이 아니면 원고에 PNG·JPG 그림을 넣지 않는다. `facts.json`과의 대조가 실패한다. 그림은 `kami-visual`로 넣는다.
- 회사가 꺼져 있으면 L0이다. 공개등급을 묻지 않고 `--form`과 `--classification`을 주지 않는다.

## 비공개정보 (항목 × 공개등급)
무엇이 비공개이고 등급마다 `allow` · `warn` · `block` 중 무엇인지는 회사 폴더의 `pii_policy.json`에 있다. 형식과 등록 명령은 `culture/README.md`에 있다.

1. `build`는 `block` 항목을 원고·`facts.json`·문서별 값·양식 문구·그림의 **사본**에서 대체 표현으로 바꾼 뒤 렌더한다. `finalize`는 `--subject`로 받은 제목에서도 바꾼다. 원본 파일은 고치지 않는다.
2. 완성본을 다시 검사한 결과가 `build` · `finalize` · `publish-check` 출력의 `pii`와 회차·패키지의 `rfm/pii_report.json`에 있다. 제목까지 검사한 결과는 패키지의 것이다. 발행을 막지 않는다. 다음 순서로 사용자에게 알린다.
   - `not_replaced`: 바꾸지 못하고 남은 차단 구문. **가장 먼저** 위치와 함께 알린다. 원고나 양식을 고쳐 다시 `build`할 수 있으면 그렇게 한다.
     - 이웃한 표 칸·행, 목록 항목, 문단에 걸친 구문은 바꾸면 표나 목록이 깨지므로 그대로 둔다. 한 칸이나 한 문단 안에서 온전히 맞는 부분만 바꾸고, 남은 부분을 원고의 줄로 적는다.
     - `picture from assets/visual-002.svg`는 회차 폴더의 그 그림 속 글자다. 이웃한 글자 요소 둘로 나뉜 구문은 바꾸지 않으므로 원본 SVG를 고친다.
   - `replaced`: 무엇을 무엇으로 몇 번 바꿨는지. `composer`가 있는 양식에서는 `facts.json`에서 바꾼 자리도 센다.
   - `warnings`: 바꾸지 않고 남긴 항목. 그대로 둘지는 사용자가 정한다.
   - `not_inspected`: 화소로 된 그림이나 글자를 도형으로 그린 그림처럼 읽지 못한 것. 검사하지 못했다고 말한다.
3. 밖으로는 `distributable`에 있는 파일만 보낸다. 패키지 폴더째 보내지 않는다. `rfm/` · `assets/` · `build.json`에는 원래 구문과 로컬 경로가 남는다.
4. 바꾸지 못해 멈추면 오류가 가리키는 자리, 자리가 없으면 그 항목의 구문이 있는 자리의 원고를 고쳐 다시 `build`한다. 바꾸지 않은 원고로 대신 만들지 않는다.
   - 렌더 전: 바꿀 곳을 원고에서 찾지 못하거나, 바꾼 원고를 kami-ko의 Pandoc으로 다시 읽었을 때 다른 글이나 문서 구조가 달라졌으면 멈춘다. 제목을 여는 링크는 제목의 새 이름으로 고치고, 이름이 겹쳐 다른 곳을 열게 되면 멈춘다. 오류에 항목 id와 원고의 줄이 있다. 그 줄의 강조·링크 같은 기호를 빼거나 문장을 바꿔 쓴다.
   - Mermaid 그림: 라벨을 끝내는 `]` 같은 부호는 전각(`［고객사］`)으로 그린다. 그래도 그릴 수 없으면 멈추고 줄을 알린다.
   - 렌더 중: 오류에 바꾼 항목의 id가 있다. `facts.json`에서만 바꾼 항목도 나온다.
5. 등록은 사용자가 말로 명시했을 때만 `pii add`로 하고 한 줄로 보고한다. 경고를 보고 스스로 등록하거나 등록을 권하지 않는다.

## 내보내기 검사
DOCX·PPTX를 HTML·PDF·양식과 대조한다. `build`는 초안 검사를, `finalize`는 최종 검사를 스스로 한다. 검사만 다시 할 때 `export-check <회차> [--final]`을 쓴다. 회차 폴더의 구성은 `scripts/document_rounds.py`와 `scripts/export_check.py` 첫머리에 있다.

1. 초안은 LibreOffice로, 최종본은 Windows Word·PowerPoint로 렌더한다. Office가 없으면 LibreOffice로 대신하고, 둘 다 없으면 파일 구조만 검사한다. 두 경우 모두 경고한다.
2. 최종 검사는 `rfm/export_review.json`을 요구한다. 기록이 그 회차의 `report.*`보다 오래됐거나 `renderer`가 이번 검사와 다르면 받지 않는다.
3. `blocks`가 있으면 종료 코드 2다. 원인을 고치고 다시 검사한다. `warnings`는 사용자에게 알린다.

| 구분 | 코드 |
|---|---|
| 차단 | `unreadable` 열리지 않음 · `content-missing` 내용 누락 · `table-as-image` 고칠 표가 그림 · `orientation` 용지 방향 · `page-overflow` 한 장 양식(`page_limit`) 넘침 · `clipped` 잘림 · `overlap` 겹침 · `font-substituted` 한글 글꼴이 바뀜 · `review-missing` 쪽 그림을 본 기록이 없거나 오래됐거나 다른 렌더러의 그림을 봄(최종만) |
| 경고 | `page-count` PDF와 쪽수가 다름 · `font-not-embedded` 글꼴이 파일에 없음 · `latin-font-substituted` 영문·숫자 글꼴이 바뀜 · `office-missing` · `renderer-missing` |

poppler-utils(`pdftotext`, `pdftocairo`, `pdffonts`, `pdftoppm`)와 `kami-ko`의 글꼴이 필요하다. WSL·Linux에서 실행한다.

## 추가 CLI 명령
```bash
python3 -B scripts/rfm.py config                                  # 2계층 병합 실효 설정 + provenance 조회
python3 -B scripts/rfm.py culture list                            # 등록된 로컬 Culture 목록 조회
python3 -B scripts/rfm.py culture init <company_slug>             # 신규 회사 Culture 뼈대 생성
python3 -B scripts/rfm.py lexicon add --source "원문" --target "교정" --confidence confirmed --evidence "근거"
python3 -B scripts/rfm.py forms list                              # 회사의 양식 목록 (forms show <양식>은 하나만)
python3 -B scripts/rfm.py form-spec --form report --classification internal --set subtitle="부제" --output form-spec.json
python3 -B scripts/rfm.py export-check <회차> [--final]            # 내보내기 검사
python3 -B scripts/rfm.py pii show                                # 비공개정보 매트릭스 조회
python3 -B scripts/rfm.py pii add --name "이름" --value "구문" --external block --replacement "[고객사]" --reason "이유"  # 등록·수정. 사용자가 명시했을 때만
python3 -B scripts/rfm.py pii remove <id>                         # 항목 삭제. 사용자가 명시했을 때만
python3 -B scripts/rfm.py pii check <파일 또는 폴더> --classification external  # 바꾸지 않고 검사만 한다
# --form을 빼면 report다. 회사가 켜져 있으면 build와 form-spec에 --classification이 꼭 있어야 한다. 회사가 꺼져 있으면 form-spec은 안내만 반환하고, build는 L0으로 렌더하고, forms와 pii는 오류로 끝난다. 켜져 있으면 Fail-Closed다.
python3 -B scripts/rfm.py publish-check --build-json <패키지>/build.json --polish-report <패키지>/rfm/polish_report.json --user-approved
# kami-ko deliver 품질 경고(visuals_coverage / table_svg_coverage)는 기본 Fail-Closed 차단하며, 예외 승인 시에만 --allow-deliver-warn-reason "<사유>"를 전달한다.
# rfm/form.json이 tables: native면 table_svg_coverage를, 표 위주 양식 minutes·work-summary면 visuals_coverage를 적용하지 않고 deliver_warnings_not_applicable에 적는다.
```

## 슬래시 명령어 (`commands/rfm-*.md`)
자연어 지시와 동일하게 아래 슬래시 명령어로 각 기능을 바로 호출할 수 있다(Claude Code는 `commands/` 자동완성, Codex·Antigravity·Hermes는 본 표를 통해 동일 라우팅).

| 명령어 | 인자 | 정본 래퍼 | 수행 내용 |
|---|---|---|---|
| `/rfm-culture` | `[list\|init\|switch\|show] [slug]` | `commands/rfm-culture.md` | 회사 Culture 목록 조회·초기화·전환(`user_config.local.yaml`)·상태 확인 |
| `/rfm-term` | `[research\|add\|list] <표현/지시>` | `commands/rfm-term.md` | 어색한 직역·내부 용어 리서치 → 교정안 제안 → 승인 후 `domain_lexicon.json` 등록 |
| `/rfm-guideline` | `[show\|add] <표지·문체·구조 지침>` | `commands/rfm-guideline.md` | 회사 공통 표지 CSS·`brand_profile.json`·`report_guidelines.md` 조회·추가 |
| `/rfm-polish` | `<input.md> [--preset ...]` | `commands/rfm-polish.md` | `rfm.py prepare` → 호스트 LLM 윤문 → `rfm.py polish` + Diff·검토 플래그 리포트 |
| `/rfm-publish` | `<polished.md> <title>` | `commands/rfm-publish.md` | 양식 선택·공개등급 확인 → `build` 회차 → 쪽 그림 확인 → `finalize` 패키지 → 비공개정보 보고 → 발행 게이트 판정 |
