# Runner node image: the OFFICIAL GitHub Actions runner base
# (ghcr.io/actions/actions-runner). It ships the runner binaries at
# /home/runner (config.sh, run.sh, externals), the .NET runtime with ICU,
# a `runner` user (uid 1001), AND python3 + openssh-client — so no apt layer
# is needed. Ansible is provisioned per CI job (ci.yml: setup-python + venv
# from requirements-ci.txt), not baked here. Renovate's docker manager bumps
# the FROM tag.
#
# Two things the official image does NOT do, hence this thin Dockerfile:
#  1. no ENTRYPOINT (CMD=/bin/bash) — add one that registers (config.sh) then
#     serves jobs (run.sh), persists .runner across image recreates, and exits
#     cleanly on a bad token (no restart loop).
#  2. no _work dir — pre-create it owned by runner so the runner-work named
#     volume initializes with runner ownership (config.sh/run.sh write as runner).
FROM ghcr.io/actions/actions-runner:2.339.0

RUN mkdir -p /home/runner/_work
COPY --chown=runner:runner entrypoint.sh /home/runner/entrypoint.sh
RUN chmod +x /home/runner/entrypoint.sh
ENTRYPOINT ["/home/runner/entrypoint.sh"]