# Culture Layer 스켈레톤 안내

이 디렉터리는 프로젝트·기업별 Culture Layer의 **공통 뼈대(스키마·중립 템플릿)**만 Git으로 추적·배포한다.

- `schema/`: `brand_profile`, `domain_lexicon`, `publish_policy` JSON 스키마.
- `templates/`: 중립 예시 템플릿(실제 기업 사명·로고·사내 용어 데이터 미포함).
- `local/`: 실제 기업별 비공개 콘텐츠 배치 공간(`.gitignore`로 Git 추적 및 외부 반출에서 완전 제외, `.gitkeep`만 추적).

## 새 프로젝트 적용 절차
1. `templates/*.example.json`을 `local/`(또는 대상 프로젝트의 로컬 설정 폴더)로 복사한다.
2. 회사 공식 사명·로고 경로·표지/머리말/바닥글·도메인 용어 사전을 채운다.
3. `python3 -B scripts/rfm.py form-spec --brand <경로> --output <form-spec.json>`으로 로고·스키마 유효성을 검증한 뒤 조판 도구(`kami-ko report ... --form-spec <form-spec.json>`)에 전달한다.
