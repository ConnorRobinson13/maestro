# Security Policy

Please report security vulnerabilities privately to connorjr13@gmail.com.

Do **not** open a public GitHub issue for security reports — this gives users
time to update before details are public.

Maestro is self-hosted and holds real credentials: the engine host token (e.g.
your Windmill URL/token), the operator API token, and whatever compute-provider
keys you configure. Reports touching credential handling, the approval/apply
gate, prompt-injection into the agent verbs, or the read/write API surface are
especially welcome.

You can expect a best-effort response within a few days. Please include enough
detail (version/commit, environment, repro steps) to reproduce the issue.
