# Culture Layer 스켈레톤 안내

이 디렉터리는 프로젝트·기업별 Culture Layer의 **공통 뼈대(스키마·중립 템플릿)**만 Git으로 추적·배포한다.

- `schema/`: `brand_profile`, `domain_lexicon`, `publish_policy`, `company_polish_rules` JSON 스키마.
- `templates/`: 중립 예시 템플릿(실제 기업 사명·로고·사내 용어 데이터 미포함).
- `local/`: 실제 기업별 비공개 콘텐츠 배치 공간(`.gitignore`로 Git 추적 및 외부 반출에서 완전 제외, `.gitkeep`만 추적).

## 회사 윤문 규칙 (`company_polish_rules.json`)
기본 윤문(`im-not-ai`) 위에 얹는 회사 규칙이다. 회사가 보고서에서 빼려는 문장(예: 면책발언)을 기능별로 적는다.

- 규칙마다 `pattern`(정규식), `unless`(예외 정규식, 선택), `scope`(`sentence` | `title`), `action`(`delete` 문장 삭제 허용 | `rewrite` 단어만 바꿈), `fix`(고치는 법), `must_hit` · `must_pass`(예문)를 둔다.
- `prepare`는 걸린 문장과 고치는 법을 `polish_brief.md`에 싣는다. `polish`는 그 문장의 삭제를 보존 게이트에서 허용하고, 남은 문장은 `unresolved_aborts`로 올려 발행을 막는다.
- 문서 제목(frontmatter `title` · `subtitle`)도 검사한다. 제목과 표는 윤문이 보호하므로 원고에서 직접 고친다.
- 꼭 남겨야 하는 문장은 `allow`에 `text`와 `reason`으로 적는다.
- 규칙을 고친 뒤 `python3 -B scripts/company_polish.py <규칙 파일>`로 예문을 확인한다(`COMPANY_POLISH OK`).
- 파일이 없으면 회사 윤문 규칙 없이 동작한다.

## 새 프로젝트 적용 절차
1. `templates/*.example.json`을 `local/`(또는 대상 프로젝트의 로컬 설정 폴더)로 복사한다.
2. 회사 공식 사명·로고 경로·표지/머리말/바닥글·도메인 용어 사전을 채운다.
3. `python3 -B scripts/rfm.py form-spec --brand <경로> --output <form-spec.json>`으로 로고·스키마 유효성을 검증한 뒤 조판 도구(`kami-ko report ... --form-spec <form-spec.json>`)에 전달한다.
