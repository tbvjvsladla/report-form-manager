# report-form-manager

`kami-ko`의 디자인 일관성과 업스트림 유지보수성을 해치지 않으면서 **회사 전용 양식(표지·로고·헤더/푸터·색상·CSS)**과 **한국어 Markdown 윤문·도메인 기술용어 교정·4대 발행 게이트**를 느슨하게 개입시키는 하네스 중립 독립 스킬입니다.

![report-form-manager 2계층 아키텍처와 kami-ko 느슨한 연결](assets/architecture.svg)

---

## 왜 2계층으로 분리했는가

- **Universal Layer (Git 추적 · 공개 배포 가능)**: 2계층 설정 로더, `im-not-ai`(MIT, 순수 Python 표준 라이브러리) 기반 Markdown 구조 보호 윤문·5축 보존 게이트, Fail-Closed `--form-spec` 생성기, 4대 발행 게이트, 슬래시 명령어 5종, 그리고 Culture Layer 스켈레톤(`culture/{schema,templates,local/.gitkeep}`)을 담습니다. 특정 회사명이나 사내 경로는 한 글자도 포함하지 않습니다.
- **Culture Layer (`.gitignore` 제외 · 로컬 전용)**: `configs/user_config.local.yaml`과 `culture/local/<company_slug>/` 아래에 실제 회사 로고(`assets/`), 표지 CSS(`styles/`), 브랜드 설정(`brand_profile.json`), 도메인 기술용어 사전(`domain_lexicon.json`), 사내 공통 작성 지침(`report_guidelines.md`), 발행 게이트 정책(`publish_policy.json`), 양식(`forms/<양식>/form.json`)을 보관합니다. 회사는 하나이고 양식은 공통과 다른 점과 간섭 계층(L1~L4)만 적습니다.

---

## 3단계 윤문 및 4대 발행 게이트 파이프라인

![report-form-manager 3단계 윤문 및 4대 발행 게이트 파이프라인](assets/polishing-pipeline.svg)

1. **구조 보호·진단 (`rfm.py prepare`)**: YAML frontmatter, fenced code, `kami-visual`/`kami-landscape`, Markdown 표, LaTeX 수식, 인라인 코드, 링크를 `⟪RFM_MASK_NNNN⟫` 토큰으로 마스킹하고, `im-not-ai` 지표 진단과 활성 회사의 `report_guidelines.md`를 묶어 `polish_brief.md`를 생성합니다.
2. **호스트 LLM 윤문**: 현재 세션의 호스트 에이전트(Claude Code · Codex · Antigravity `agy` · Hermes 등)가 `polish_brief.md`와 `masked_source.md`를 읽어 프리셋 강도와 문체 프로필에 맞춰 윤문합니다.
3. **사후 검증·복원·언마스킹 (`rfm.py polish --candidate-md`)**:
   - `company_polish_rules.json` 적용: 회사가 빼려는 문장(면책발언 등)의 삭제를 보존 게이트에서 허용하고, 남은 문장은 `unresolved_aborts`로 올려 발행을 막습니다.
   - `domain_lexicon.json` 적용: `confirmed` 항목은 자동 치환하고, 문맥 구분이 필요한 `uncertain` 항목은 원문을 유지한 채 검토 플래그(`terminology_review`)만 발행합니다.
   - `im-not-ai` 국소 복원 3종(삽입 쉼표 제거 · 양태 복원 · 어휘 복원)과 문단별 엄격 수치 보존·과변화 롤백 게이트, 5축 `verify_gates`를 실행합니다.
   - 마스킹한 구조 블록을 바이트 단위로 원복하고 Unified Diff와 JSON 리포트를 출력합니다.
4. **회차·확정·발행 게이트 (`rfm.py build` → `rfm.py finalize` → `rfm.py publish-check`)**:
   - `build`는 호출한 프로젝트의 `temp/rfm-work/`에 한 회차를 `kami-ko`로 렌더하고 초안 검사를 합니다. `finalize`는 최종 검사를 통과한 회차만 `Generation_docs/`의 정식 패키지로 만듭니다. 참고 자료는 패키지의 `rfm/`에 들어갑니다.
   - 회사 프로필, 양식(`--form`), 문서별 값(`--set`), 문서분류(`--classification`) 순으로 합성합니다. 양식이 선언한 계층보다 넓게 간섭하면 거절합니다.
   - `build`는 회사 폴더의 `pii_policy.json`이 문서의 공개등급에서 차단하는 구문을 사본에서 대체 표현으로 바꿔 렌더합니다. 바꾼 원고를 다시 읽어 다른 글이나 구조가 달라졌으면 렌더하지 않고 멈춥니다. 표 칸이나 문단에 걸쳐 바꾸지 않은 구문은 보고에 남깁니다. 완성본을 다시 검사한 결과는 `rfm/pii_report.json`에 적으며, 남은 구문이 있어도 발행을 막지 않습니다. 밖으로는 이 보고의 `distributable`에 있는 파일만 보냅니다.
   - 브랜드 프로필이나 로고 파일이 누락·손상되면 기본 양식으로 조용히 폴백하지 않고 즉시 중단(Fail-Closed)합니다.
   - 최종 발행은 `brand_applied` ∧ `deliver.ready`(`facts.json` 포함) ∧ `deliver_warnings_resolved`(`visuals_coverage`·`table_svg_coverage` 미해소 `WARN` 없음, 또는 명시적 `--allow-deliver-warn-reason`. 편집 가능한 표를 쓰는 양식과 표 위주 양식에는 해당 경고를 적용하지 않습니다) ∧ `unresolved_aborts == []` ∧ `user_approved` 조건을 모두 충족할 때만 허용합니다.

---

## 2계층 설정 구조 (`configs/`)

사용자는 공개 Knob 4개만 다룹니다.

```yaml
# configs/user_config.yaml (기본값 · Git 추적)
# 회사 활성화는 Git 제외 파일 configs/user_config.local.yaml에서 덮어쓴다.
schema_version: 2
active_preset: assertive      # conservative | balanced | assertive
style_profile: bullet-concise # bullet-concise | narrative
active_culture: null          # <company_slug> | null (도메인 특화 OFF)
# export_tools:               # 렌더와 검사에 쓸 프로그램. 없으면 PATH에서 찾는다
#   kami_ko: /path/to/kami-ko # 없으면 이 스킬 옆의 kami-ko를 먼저 찾는다
#   libreoffice: /path/to/soffice
#   powershell: none          # none: 이 PC에 없는 것으로 본다
#   timeout_s: 120
```

- 우선순위: `CLI 플래그 (--preset/--style-profile/--culture)` > `--user-config` > `configs/user_config.local.yaml` > `configs/user_config.yaml`
- 프리셋별 세부 임계치와 보존·게이트 규칙은 `configs/backend_config.yaml`에서 별도 관리합니다.

---

## 슬래시 명령어 (`commands/rfm-*.md`)

자연어 지시와 동일하게 아래 5개 슬래시 명령어를 사용할 수 있습니다. (Claude Code는 `commands/` 자동완성, Codex · Antigravity · Hermes는 `SKILL.md` 라우팅 표로 동일 동작)

| 명령어 | 인자 | 수행 내용 |
|---|---|---|
| `/rfm-culture` | `[list\|init\|switch\|show] [slug]` | 회사 Culture 목록 조회, 신규 회사 스캐폴딩, `active_culture` 전환, 상태 점검 |
| `/rfm-term` | `[research\|add\|list] <표현/지시>` | 어색한 직역·내부 용어 리서치 → 교정안 제안 → 승인 후 `domain_lexicon.json` 등록 |
| `/rfm-guideline` | `[show\|add] <표지·문체·구조 지침>` | 표지 CSS·`brand_profile.json`·`report_guidelines.md` 조회 및 추가 |
| `/rfm-polish` | `<input.md> [--preset ...]` | 3단계 윤문 실행 + Before/After Diff 및 `terminology_review` 검토 플래그 출력 |
| `/rfm-publish` | `<polished.md> <title>` | 양식 선택·공개등급 확인 → `build` 회차 → 쪽 그림 확인 → `finalize` 패키지 → 비공개정보 보고 → 4대 발행 게이트 검증 |

---

## 빠른 시작 (CLI)

```bash
# 1. 현재 2계층 병합 설정 및 출처(provenance) 확인
python3 -B scripts/rfm.py config

# 2. 신규 회사 Culture 작업공간 생성 (.gitignore 제외 영역) 및 로컬 활성화
python3 -B scripts/rfm.py culture init acme
# → culture/local/acme/{brand_profile.json,domain_lexicon.json,publish_policy.json,report_guidelines.md,company_polish_rules.json,forms/report/form.json,assets/,styles/}
# brand_profile.json·로고(assets/)를 채운 뒤, Git 제외 파일 configs/user_config.local.yaml에 active_culture: acme 기재
# (또는 아래 각 명령에 --culture acme 플래그로 일회성 지정 가능)

# 3. 도메인 기술용어 등록 (confirmed: 자동 교정 / uncertain: 원문 유지 + 검토 플래그)
python3 -B scripts/rfm.py lexicon add --culture acme \
  --source "4팔" --target "4개 실험군(대조군 포함)" \
  --confidence confirmed --evidence "영어 벤치마크 용어 4-arm 직역 교정"

# 4. 3단계 윤문 및 사후 검증
python3 -B scripts/rfm.py prepare --culture acme --input source.md --out-dir _work/prep
# (호스트 LLM이 _work/prep/polish_brief.md를 읽고 masked_source.md → candidate_masked.md 작성)
python3 -B scripts/rfm.py polish --culture acme \
  --input source.md --candidate-md _work/prep/candidate_masked.md \
  --output _work/polished.md --report _work/polish_report.json --diff _work/polish.diff

# 5. 한 회차를 렌더하고 초안 검사 (원고 옆에 facts.json이 있어야 한다)
#    5와 6은 호출한 프로젝트의 루트에서 scripts/rfm.py의 절대 경로로 실행한다. 회차와 패키지가 그 폴더에 생긴다
#    forms list로 양식과 필요한 값을 확인하고, 공개등급은 internal | confidential | external 중에서 사용자가 정한다. 기본값은 없다
python3 -B scripts/rfm.py forms list --culture acme
python3 -B scripts/rfm.py build _work/polished.md --culture acme \
  --original source.md --polish-report _work/polish_report.json \
  --form report --classification external --set subtitle="1분기 운영 현황"

# 6. 최종 검사 → 쪽 그림을 보고 rfm/export_review.json 작성 → 다시 실행하면 정식 패키지 (SKILL.md의 「문서 만들기」)
python3 -B scripts/rfm.py finalize temp/rfm-work/polished/01 --culture acme --subject "1분기 운영 보고"

# 7. 사용자 승인 뒤 발행 게이트 판정. 문서를 복사하지는 않는다
python3 -B scripts/rfm.py publish-check --culture acme \
  --build-json Generation_docs/<패키지>/build.json \
  --polish-report Generation_docs/<패키지>/rfm/polish_report.json --user-approved
```

---

## 라이선스 및 출처

- `vendor/im_not_ai/`에는 MIT 라이선스의 `im-not-ai` 런타임 및 참조 지침이 포함되어 있으며, 전문은 [LICENSE.im-not-ai](LICENSE.im-not-ai)에서 확인할 수 있습니다.
