# 지난 대화·결정 파일 모으기와 회고 초안

실시간 훅은 설치한 뒤의 대화만 받습니다. `makara.harvest`는 이미 끝난 대화와 다른 저장소에 적어 둔 결정 파일을 나중에 읽어 Makara 원문으로 보냅니다. 마일스톤이 지나면 그 근거를 묶어 회고 초안도 만듭니다. 세 기능 모두 읽기만 합니다. 에이전트의 기록 파일이나 등록한 저장소에는 쓰지 않습니다.

Linux 또는 WSL에서 설치된 런타임 폴더에서 실행합니다.

```sh
cd ~/.local/share/makara/runtime
python3 -m makara.harvest conversations --dry-run   # 건수만 확인, 쓰기 없음
```

## 1. 에이전트 대화

`~/.local/share/makara/harvest.json`에 `"enabled": true`가 있어야 실제로 큐에 넣습니다. `--dry-run`은 설정 없이도 됩니다.

```json
{
  "enabled": true,
  "hosts": ["claude", "antigravity", "opencode", "codex"],
  "since": "2026-01-01",
  "settle_minutes": 30,
  "allowed_providers": [],
  "excluded_paths": []
}
```

| 에이전트 | 읽는 곳 |
|---|---|
| Claude Code | `~/.claude/projects/*/*.jsonl` |
| Antigravity | `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl` |
| OpenCode | `~/.local/share/opencode/opencode.db` (읽기 전용으로 엽니다) |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl`. `hosts`에 `"codex"`를 넣었을 때만 읽습니다 |

Windows 쪽 홈에 기록이 있으면 `"roots": ["/mnt/c/Users/<사용자>"]`처럼 WSL 경로로 지정합니다. 없으면 현재 사용자 홈을 봅니다.

- 사용자 입력과 각 턴의 마지막 응답만 가져옵니다. 도구 출력, 추론, 하위 에이전트 대화는 넣지 않습니다.
- 프로젝트 배정은 `capture.json`의 매핑과 제외 폴더를 그대로 따릅니다. 설치 때 `--project-dir`로 허용한 폴더와 그 하위 폴더의 대화만 모이고, `/tmp`는 기본으로 제외합니다.
- 등록하지 않은 폴더까지 모으려면 `harvest.json`에 `"mode": "all_projects"`를 넣습니다. Git 작업 루트마다 새 프로젝트 범위가 생기며, 서비스 설정(`config.json`의 `capture`)에서 자동 프로젝트 등록이 켜져 있어야 저장됩니다.
- 마지막 턴의 응답은 세션이 `settle_minutes` 동안 조용해진 뒤에 넣습니다.
- `[비공개]`로 시작하는 입력부터 그 세션의 나머지는 넣지 않습니다. 실시간 훅도 같은 규칙을 따릅니다.
- 다른 에이전트나 자동화가 보낸 입력(작업 지시문, 알림, 웹훅 본문 등)은 사람의 말이 아니므로 뺍니다. 그 입력에 대한 응답도 뺍니다.
- 메시지마다 고정된 키를 씁니다. 다시 실행해도 중복으로 저장되지 않고, 훅이 이미 받은 메시지는 건너뜁니다.
- `allowed_providers`가 비어 있으면 로컬 오너만 볼 수 있습니다. Honcho나 다른 제공자와 공유하려면 직접 추가합니다.

## 2. 결정 파일

다른 저장소에 `decisions.md`, `handoff.md`, `retro.md` 같은 기록을 남긴다면 `~/.local/share/makara/decision-sources.json`에 등록합니다.

```json
{"sources": [{
  "id": "team-contests",
  "label": "팀 공모전 기록",
  "root": "/path/to/team-contests",
  "units": "contests/*",
  "files": ["decisions.md", "handoff.md", "retro.md"],
  "templates": "templates"
}]}
```

`## Dec-N 제목 — 날짜, 작성자` 블록은 결정 하나씩, 다른 파일은 내용이 있는 `##` 섹션마다 원문이 됩니다. 비어 있는 템플릿 섹션은 건너뜁니다. 파일이 바뀌면 새 원문이 생기고 이전 것은 이력으로 남습니다. `units`가 없으면 저장소 전체가 한 프로젝트입니다. `scopes`로 단위 폴더를 기존 프로젝트 범위에 연결할 수 있습니다.

```sh
python3 -m makara.harvest decisions
```

## 3. 회고 초안

마감, 결과 발표, 출시, 프로젝트를 끝내거나 방향을 돌린 결정이 지나면 그 프로젝트의 회고 초안을 `~/.local/share/makara/drafts/retro/`에 만듭니다. 모델을 부르지 않고 기록을 그대로 묶습니다. 선택과 이유, 기각한 선택지, 바뀐 판단, 재사용할 자산, 대화 근거로 나누고, 기록에 없는 것은 추측하지 않고 "확인 필요"에 적습니다.

```sh
python3 -m makara.harvest retro scan
python3 -m makara.harvest retro add-milestone --scope projects/<이름> --label "1.0 출시" --date 2026-12-01 --kind release
python3 -m makara.harvest retro list
python3 -m makara.harvest retro apply <초안 ID> --owner-requested
```

초안은 위키가 아닙니다. 읽고 고친 뒤 `apply`를 실행해야 프로젝트 위키에 `knowledge/retro-*` 문서로 들어갑니다. 이 단계는 일반 위키 갱신과 같은 출처·권한·버전 검사를 거칩니다.

## 한 번에 실행하기와 정리

```sh
python3 -m makara.harvest run              # 대화 + 결정 파일 + 회고 초안
python3 -m makara.harvest status
python3 -m makara.harvest cleanup          # 지울 후보 건수만 출력
python3 -m makara.harvest cleanup --apply  # 기계 입력과 대체된 복사본 삭제
```

출력에는 건수와 경로만 나오고 대화 본문은 나오지 않습니다. 큐에 넣은 것은 아직 저장된 것이 아닙니다. 실행 중인 Makara 서비스가 보낸 뒤에 저장됩니다. 정기 실행은 설치기가 등록하지 않습니다. 필요하면 cron 등에 직접 등록하세요.

```sh
*/30 * * * * cd "$HOME/.local/share/makara/runtime" && python3 -m makara.harvest run >/dev/null 2>&1
```

수집을 멈추려면 `harvest.json`의 `enabled`를 `false`로 바꿉니다. 이미 저장된 원문은 그대로 남습니다.
