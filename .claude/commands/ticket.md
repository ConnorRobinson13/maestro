Work on GitHub issue $ARGUMENTS in this session. Follow these steps:

1. Fetch the full issue: `gh issue view $ARGUMENTS --repo ConnorRobinson13/maestro --json title,body,labels`
2. Read all relevant existing code referenced by or related to the issue
3. Check the DB schema if the issue touches backend/data: `docker exec infra-postgres-1 psql -U maestro -d maestro -c "\dt"`
4. Implement everything needed to satisfy the acceptance criteria in the issue
5. When done, move the card to Done on the project board (via `gh` or the board UI).
6. Close the issue: `gh issue close $ARGUMENTS --repo ConnorRobinson13/maestro`

Rules:
- Do not start building until you have read the full issue and all relevant code
- Add ⚠️ PLEASE DISCUSS WITH CONNOR BEFORE BUILDING ANYTHING if you are uncertain about scope or architecture
- Follow all rules in CLAUDE.md (single-line commit messages, no Co-Authored-By)
- Run the dev server and verify the feature works before marking Done if it touches frontend
