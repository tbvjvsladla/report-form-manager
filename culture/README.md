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
├─ publish_policy.json report_guidelines.md
├─ pii_policy.json     비공개정보 매트릭스. 첫 항목을 등록할 때 생긴다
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

## 비공개정보 매트릭스 (`pii_policy.json`)
무엇이 비공개이고 공개등급마다 어떻게 다루는지를 항목별로 적는다. 형식은 `schema/pii_policy.schema.json`에, 가짜 값으로 쓴 예시는 `templates/pii_policy.example.json`에 있다. 실제 값은 `culture/local/`에만 둔다.

- 항목은 `values`(정확한 구문, 대소문자 구분), `format`(내장 형식), `pattern`(정규식) 중 하나로 찾는다. `pattern`에는 `must_hit`·`must_pass` 예문이 있어야 한다.
- `values`와 `allow`의 구문은 문서와 같은 방법으로 읽는다. 이어진 공백과 특수 공백은 한 칸으로 보고, 앞뒤 공백과 보이지 않는 글자는 뺀다. 그러면 비는 구문은 거절한다.
- `pattern`의 `^`와 `$`는 한 줄의 처음과 끝이다. 제목·목록의 기호, 표의 칸 경계, 줄 앞뒤의 공백은 줄에 넣지 않는다.
- 바꿀 때는 제목·문단·목록 항목·표의 칸을 저마다 한 줄로 읽고, 그 안의 줄바꿈은 공백으로 본다. 문단 안의 수식과 그림은 그 앞뒤를 나눈다. 그래서 `^…$`는 이렇게 나눈 글 전체와 맞을 때만 바꾸고, 완성본의 한 줄에만 맞으면 `not_replaced`로 보고한다. `.+`는 원고의 다음 줄까지 가릴 수 있다. 코드 블록에서는 `pattern`과 `format`을 줄마다 찾고, `values`의 구문은 줄을 넘어서도 찾는다.
- `matrix`의 `confidential`과 `external`에 `allow`(허용) · `warn`(경고) · `block`(차단)을 적는다. 적지 않은 칸은 경고다. 내부용은 언제나 허용이므로 적지 않는다.
- 차단한 구문은 `build`와 `finalize`가 사본에서 `replacement`로 바꾼다. 적지 않으면 `[비공개]`다. 대체 표현 자체가 차단되는 항목은 거절한다.
- 내장 형식 `email` · `kr_phone` · `kr_rrn` · `credit_card` · `local_path` · `secret`은 등록하지 않아도 경고한다. `url` · `ip` · `mac_address`는 등록했을 때만 찾는다.
- 비밀번호나 토큰은 `values`에 적지 않고 `format: "secret"`으로 잡는다.
- `allow`에 `value`와 `reason`으로 적은 구문 안에서 걸린 것은 무시한다.
- `schema_version: 1` 파일은 읽지 않는다. 옮기는 방법은 오류 메시지에 있다.

```bash
python3 -B scripts/rfm.py pii show
python3 -B scripts/rfm.py pii add --name "고객사 이름" --value "샘플상사" --value "Sample Corp" \
  --confidential warn --external block --replacement "[고객사]" --reason "계약상 비공개"
python3 -B scripts/rfm.py pii remove <id>
python3 -B scripts/rfm.py pii check <파일 또는 폴더> --classification external
```

같은 이름으로 다시 `add`하면 준 값만 바뀐다. `--value`를 주면 구문 목록 전체를 바꾼다.

`pii check`는 파일을 바꾸지 않고 검사만 한다. 걸린 값은 가리고 위치만 보인다. 폴더를 검사할 때 `X.print.svg` 옆에 원본 `X.svg`가 있으면 원본의 글자를 읽는다. `.md`는 kami-ko의 Pandoc으로 읽어, 강조·링크·각주 같은 기호로 나뉜 구문도 찾는다.

화소로 된 그림이나 글자를 도형으로 그린 그림처럼 읽지 못한 것은 `not_inspected`에 나온다. `not_inspected`는 파일과 이유마다 한 줄이고, `count`가 자리 수, `where`가 첫 자리다. 한 폴더의 그림 파일은 한 줄로 묶는다. PDF의 메모·책갈피·그림 대체 텍스트와 도형으로 그린 글자는 읽지 못하므로, 본문을 읽은 PDF에도 한 줄이 나온다. kami-ko가 없거나 Pandoc이 거절한 `.md`는 적힌 글자로만 검사하고 `not_inspected`에 적는다.

회사 로고 파일과 `extra_css_path` 파일의 글자는 바꾸지 않는다. 거기서 읽은 차단 구문은 `not_replaced`에, 화소로 된 로고는 `not_inspected`에 나온다.

## 새 프로젝트 적용 절차
1. `python3 -B scripts/rfm.py culture init <company_slug>`로 회사 폴더를 만든다.
2. 회사 공식 사명·로고 경로·표지/머리말·문서분류 문구·도메인 용어 사전을 채운다.
3. `python3 -B scripts/rfm.py form-spec --culture <company_slug> --form report --classification internal --set subtitle=<부제> --output <form-spec.json>`으로 로고·스키마 유효성을 검증한다. 문서는 `rfm.py build`로 만든다(`SKILL.md`의 「문서 만들기」).
