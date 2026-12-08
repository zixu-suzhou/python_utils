# python_utils
utils written by python

## SSH connectivity check

Use `xsh probe bench01` for one configured alias or `xsh probe --all` for all servers and jump hosts (up to eight in parallel). The probe checks ping and TCP, then runs only `true` over the configured SSH route. A failed ping alone does not mean the host is down.

Use `--kb PATH` to override the default inventory at `/home/hdz2szh/workspace/knowledge_base/environment/xsh-remote-hosts.md`. Each alias gets one `VERDICT` line. Exit codes: `0` OK, `2` unknown alias, `10` KB drift, `11` authentication failed, `12` port closed, `13` timeout, `14` jump host down, `15` connection unavailable. Network errors take precedence over drift; `--all` returns the highest code.

## PE2 vehicle latency report

[Usage and report contract](pe2_latency_report/README.md).

Run `./pe2_latency_report/run.sh BAG_OR_INCIDENT [BAG_OR_INCIDENT ...]` to analyze combined vehicle bags or download incident recordings and generate an offline report.

