# Culture Layer 스켈레톤 안내

이 디렉터리는 프로젝트·기업별 Culture Layer의 **공통 뼈대(스키마·중립 템플릿)**만 Git으로 추적·배포한다.

- `schema/`: `brand_profile`, `form`, `domain_lexicon`, `publish_policy`, `company_polish_rules`, `pii_policy` JSON 스키마.
- `templates/`: 중립 예시 템플릿(실제 기업 사명·로고·사내 용어 데이터 미포함).
- `local/`: 실제 기업별 비공개 콘텐츠 배치 공간(`.gitignore`로 Git 추적 및 외부 반출에서 완전 제외, `.gitkeep`만 추적).

## 회사 폴더
회사 하나가 폴더 하나다. 양식이나 제출처마다 회사를 따로 만들지 않는다.

```text
culture/local/<company_slug>/
├─ brand_profile.json  domain_lexicon.json  company_polish_rules.json
├─ pii_policy.json     publish_policy.json  report_guidelines.md
├─ assets/  styles/    회사 공통 로고와 표지 CSS(L1). 모든 양식이 물려받는다
└─ forms/<양식>/       form.json과 그 양식에만 필요한 파일
```

### 양식 (`forms/<양식>/form.json`)
형식은 `schema/form.schema.json`에 있다.

- `layer`에 간섭 계층(`L1`~`L4`)을 선언한다. `css` · `tables` · `cover_page` · `overrides.style.extra_css`는 L2부터, `writer` · `orientation`은 L3부터, `composer`는 L4에서 쓴다. 선언한 계층보다 넓은 필드가 있으면 거절한다.
- `outputs`는 `["html", "pdf", "docx"]`와 `["html", "pdf", "pptx"]` 중 하나다. `pptx`에는 `composer`가 있어야 한다.
- `overrides`에는 `brand_profile.json`과 다른 값만 적는다. `logo_path`는 회사 폴더 기준이다.
- `values`는 문서마다 받는 값이다. `target`이 있으면 form-spec의 그 자리에 들어간다.
- `writer`와 `composer`는 `python3 <파일> CONTEXT.json <폴더>`로 불린다. 받는 값과 남길 파일은 `scripts/document_rounds.py` 첫머리에 있다. 맞지 않는 원고는 이유를 표준 오류에 적고 0이 아닌 종료 코드로 거절한다.
- 표지가 없는 양식은 `cover_page: false`를 적는다. `kami-ko`는 첫 쪽 바닥글을 비우므로 이 값이 있어야 첫 쪽에도 분류 바닥글이 나온다.

### 문서분류 (`brand_profile.json`의 `classifications`)
`internal` · `confidential` · `external`마다 표지 줄(`cover`)과 왼쪽 바닥글(`footer`)을 적는다. `external`에는 `--mark-confidential`을 줄 때 쓰는 `footer_confidential`도 적는다. `page.footer_left`, 문서분류를 적은 `cover.meta_extra`, 표지 문구(`eyebrow` · `subtitle` · `meta_extra`)·머리글·바닥글·CSS에 적은 `CONFIDENTIAL`은 분류를 바꿔도 남으므로 거절한다. 문서별 값과 `external`의 `cover` · `footer`에 적은 것도 같다. `--mark-confidential`을 준 때만 받는다.

### 옛 회사 폴더 옮기기
- `forms/report/form.json`을 `templates/report_form.example.json`에서 만들고, 문서마다 다른 `cover.subtitle`은 프로필에서 지운다.
- `page.footer_left`와 `cover.meta_extra`의 문서분류를 `classifications`로 옮긴다.
- `publish_policy.json`의 `target_dir`을 지운다. RFM은 문서를 복사하지 않으며, 이 값이 남아 있으면 `publish-check`가 거절한다.
- `output.stem`을 지운다. 이 값은 더 쓰이지 않고 파일 이름은 `report.*`다.

## 회사 윤문 규칙 (`company_polish_rules.json`)
기본 윤문(`im-not-ai`) 위에 얹는 회사 규칙이다. 회사가 보고서에서 빼려는 문장(예: 면책발언)을 기능별로 적는다.

- 규칙마다 `pattern`(정규식), `unless`(예외 정규식, 선택), `scope`(`sentence` | `title`), `action`(`delete` 문장 삭제 허용 | `rewrite` 단어만 바꿈), `fix`(고치는 법), `must_hit` · `must_pass`(예문)를 둔다.
- `prepare`는 걸린 문장과 고치는 법을 `polish_brief.md`에 싣는다. `polish`는 그 문장의 삭제를 보존 게이트에서 허용하고, 남은 문장은 `unresolved_aborts`로 올려 발행을 막는다.
- 문서 제목(frontmatter `title` · `subtitle`)도 검사한다. 제목과 표는 윤문이 보호하므로 원고에서 직접 고친다.
- 꼭 남겨야 하는 문장은 `allow`에 `text`와 `reason`으로 적는다.
- 규칙을 고친 뒤 `python3 -B scripts/company_polish.py <규칙 파일>`로 예문을 확인한다(`COMPANY_POLISH OK`).
- 파일이 없으면 회사 윤문 규칙 없이 동작한다.

## Culture PII 보호 정책 (`pii_policy.json`)
`company_polish_rules.json`은 산문 윤문 규칙이라 코드블록·인라인 코드·표·일반 frontmatter를 건너뛴다. 외부 배포용 보고서에서 민감정보·로컬 경로·비공개 프로젝트명·회사명을 누수 없이 차단하려면 `pii_policy.json`(`enabled: true`)을 사용한다.

- LangChain `PIIMiddleware` 패턴(내장 감지기 + 커스텀 정규식, 전략 `block`·`redact`·`mask`·`hash`, 정확한 값 기반 `allowlist`, 결정론적 스팬 중첩 해소)을 Python 표준 라이브러리만으로 구현했다.
- `prepare`는 전 영역 탐지 결과를 `polish_brief.md`에 싣고, `polish`는 본문·frontmatter·펜스/인라인 코드·표·링크에 남은 위반을 `unresolved_aborts`로 차단하며, `publish-check`는 최종 `report.html`·`report.pdf`·`report.docx`(본문·`docProps` 메타데이터)까지 Fail-Closed로 재검사한다.
- 외부 배포 폴더 검수 시 `rfm.py pii-scan <배포폴더> --strict-external`로 본문 PII와 함께 내부 파일(`rfm/original.md`, `rfm/sources.json`, `build.json` 등) 잔존 여부를 함께 점검한다.
- 규칙을 고친 뒤 `python3 -B scripts/pii_middleware.py <pii_policy.json>` 또는 `rfm.py pii-scan --selftest`로 `must_hit`/`must_pass` 예문을 확인한다(`PII_POLICY OK`).
- 파일이 없거나 `enabled: false`이면 PII 게이트 없이 기존과 동일하게 동작한다.

## 새 프로젝트 적용 절차
1. `python3 -B scripts/rfm.py culture init <company_slug>`로 회사 폴더를 만든다.
2. 회사 공식 사명·로고 경로·표지/머리말·문서분류 문구·도메인 용어 사전을 채운다.
3. `python3 -B scripts/rfm.py form-spec --culture <company_slug> --form report --set subtitle=<부제> --output <form-spec.json>`으로 로고·스키마 유효성을 검증한다. 문서는 `rfm.py build`로 만든다(`SKILL.md`의 「문서 만들기」).
