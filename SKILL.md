---
name: report-form-manager
description: "독립 보고서 양식·윤문 관리 스킬. 2계층 설정(user_config/backend_config)과 멀티 회사 Culture Layer(active_culture)를 지원하며, (1) im-not-ai 기반 호스트 LLM 윤문 오케스트레이션(prepare -> LLM -> polish)·국소 복원·5축/수치 보존 게이트, (2) 프로젝트별 도메인 기술용어 교정 학습·불확실 용어 검토 플래그, (3) 회사 양식 오버레이(--form-spec) 및 Fail-Closed 발행 게이트를 제공한다."
license: MIT
metadata:
  version: "0.3.0"
  runtime: "Python 3.10+ stdlib only (zero external runtime dependencies)"
  lineage: "2-tier config + multi-culture skeleton + host LLM orchestration over MIT-licensed im-not-ai core"
---

# report-form-manager

이 스킬은 하네스 중립 단일 진입점(Claude Code, Codex, Antigravity CLI, Hermes 공통)이다.

## 설정 2계층 구조
1. **사용자 공개 Knob (`configs/user_config.yaml` 추적 / `configs/user_config.local.yaml` Git 제외 우선 로드)**:
   - 사용자가 조절하는 항목은 정확히 3개다(미등록 키 입력 시 즉시 거부):
     - `active_preset`: `conservative` | `balanced` | `assertive` (정규식 티어 + 호스트 LLM 개입 강도 통합 제어)
     - `style_profile`: `bullet-concise` (개조식 보고서, C-2 불릿 보존) | `narrative` (서술형 논문·장문)
     - `active_culture`: `<company_slug>` (`culture/local/<slug>/` 로드) | `null` (또는 `none` → 도메인 특화 레이어 OFF)
2. **백엔드·불변 계약 (`configs/backend_config.yaml` 추적)**:
   - `style_profiles`, `presets` (`deterministic_tiers` + `llm_intervention` + 변경률 임계값), `preservation`, `terminology`, `overlay`, `publish_gate`.

## 멀티 회사 Culture Layer (`culture/local/<company_slug>/`)
- `culture/schema/`와 `culture/templates/`만 Git 추적·반출한다.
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
   - 도메인 용어 사전(`confirmed` 자동 적용 / `uncertain` 원문 유지+플래그) → `im-not-ai` 국소 복원 3종 → 수치 보존·과변화(`max_change_rate_warn`/`abort`) 문단 롤백 → 5축 `verify_gates` 검증 → 구조 블록 바이트 복원.

## 추가 CLI 명령
```bash
python3 -B scripts/rfm.py config                                  # 2계층 병합 실효 설정 + provenance 조회
python3 -B scripts/rfm.py culture list                            # 등록된 로컬 Culture 목록 조회
python3 -B scripts/rfm.py culture init <company_slug>             # 신규 회사 Culture 뼈대 생성
python3 -B scripts/rfm.py lexicon add --source "원문" --target "교정" --confidence confirmed --evidence "근거"
python3 -B scripts/rfm.py form-spec --output form-spec.json       # active_culture 기반 --form-spec 생성 (OFF 시 안내 반환, 활성 시 Fail-Closed)
python3 -B scripts/rfm.py publish-check --build-json out/build.json --polish-report polish_report.json --user-approved
# kami-ko deliver 품질 경고(visuals_coverage / table_svg_coverage)는 기본 Fail-Closed 차단하며, 예외 승인 시에만 --allow-deliver-warn-reason "<사유>"를 전달한다.
```

## 슬래시 명령어 (`commands/rfm-*.md`)
자연어 지시와 동일하게 아래 슬래시 명령어로 각 기능을 바로 호출할 수 있다(Claude Code는 `commands/` 자동완성, Codex·Antigravity·Hermes는 본 표를 통해 동일 라우팅).

| 명령어 | 인자 | 정본 래퍼 | 수행 내용 |
|---|---|---|---|
| `/rfm-culture` | `[list\|init\|switch\|show] [slug]` | `commands/rfm-culture.md` | 회사 Culture 목록 조회·초기화·전환(`user_config.local.yaml`)·상태 확인 |
| `/rfm-term` | `[research\|add\|list] <표현/지시>` | `commands/rfm-term.md` | 어색한 직역·내부 용어 리서치 → 교정안 제안 → 승인 후 `domain_lexicon.json` 등록 |
| `/rfm-guideline` | `[show\|add] <표지·문체·구조 지침>` | `commands/rfm-guideline.md` | 회사 공통 표지 CSS·`brand_profile.json`·`report_guidelines.md` 조회·추가 |
| `/rfm-polish` | `<input.md> [--preset ...]` | `commands/rfm-polish.md` | `rfm.py prepare` → 호스트 LLM 윤문 → `rfm.py polish` + Diff·검토 플래그 리포트 |
| `/rfm-publish` | `<polished.md> <out_dir>` | `commands/rfm-publish.md` | Fail-Closed `form-spec` → `kami-ko --form-spec` 렌더링 → 4대 발행 게이트 판정 |
