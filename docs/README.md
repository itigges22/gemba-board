# Where things live

The repository is laid out like a library: one subject for each folder, and the name of the folder tells the
subject. [Decision record 0003](decisions/0003-repository-layout.md) gives the rules. A change that moves a folder
changes its line in this table.

| Folder | What it holds |
| --- | --- |
| `gemba/` | The board: one Python package. `cli.py` is the command `gemba`, and `jobs.py` runs the scheduled jobs. |
| `gemba/work/` | The work items and their records: the ledger, the workflow, the roadmap and the protected journal. |
| `gemba/accounts/` | Accounts, roles, passkeys, the first-run set-up and the administrator command `gemba-admin`. |
| `gemba/agents/` | The autopilot, the choice of models, the factory lead, the Factory QA Agent, the limits and the nodes. |
| `gemba/agents/agent_host/` | The files for a machine that runs agent sessions: the session script, one file for each agent tool (`harnesses/`) and one file for each repository host (`forges/`). |
| `gemba/notices/` | The notices to a phone and the alerts of the factory. |
| `gemba/measures/` | The measures and charts. `own_scan.py` measures the code and `own_checks.py` reads the automatic checks, with no set-up. `feeds.py` holds the optional feeds that read GitHub and SonarCloud from a registry file. |
| `gemba/pages/` | The web application. `web.py` makes the application. `board.py` holds what the route files share, and `boundary.py` checks each request before its route. Each group of routes has its own file: `work_routes.py` (the Factory floor, the work lists, Search and the work item, with `work_view.py` for what they show), `measures_routes.py`, `roadmap_routes.py` (Roadmap and Improvements), `factory_routes.py` (Departments, Agents, Alerts and "Talk to the factory"), `project_routes.py` (the Code page and the Plans page, with `file_views.py` for pictures, PDF and documents), `help_routes.py`, `account_routes.py` (set-up, sign-in, passkeys, personal settings), `settings_routes.py` (the Settings page) and `shell_routes.py` (what each page uses). The other files make the data of each page, and `templates/` holds the server templates. The built React pages go to `dist/`, which git does not hold. |
| `gemba/vault/` | The optional vault: signed receipts of each edit on a second machine. |
| `ui/` | The source of the React pages. `npm run build` builds them into `gemba/pages/dist`. `Editor.tsx` is the code editor of the Code page (CodeMirror), and `commitGraph.ts` places the lines of its commit graph. |
| `tests/` | The Python tests. `tests/gemba/<folder>/` tests `gemba/<folder>/`, and `tests/tools/` tests `tools/`. `tests/e2e/` holds the rehearsal, which runs in Docker and not in `pytest`. |
| `docs/` | The guides, loose in the folder, and the decision records in `decisions/`. |
| `deploy/` | The scripts for the optional vault machine. `Dockerfile` and `docker-compose.yml` stay at the root, where Docker looks. |
| `tools/` | The checks that CI runs: the complexity limits (`quality/`), the export check and the check of protected records. |
| `.github/` | The files that GitHub reads: the contributing guide, the security policy and the workflow. |

## Guides

- [Quick start on one computer](quick-start.md)
- [Commands: start, stop and update](commands.md)
- [Run the agents on a second machine](nodes.md)
- [Accounts and roles](roles.md)
- [The vault, an optional second machine](vault.md)
- [How the factory works](autopilot-factory.md)
- [Compatibility of versions](compatibility.md)
- [The rehearsal: one item from capture to merge, with no agent tool](rehearsal.md)
- [Add an agent tool](../gemba/agents/agent_host/harnesses/README.md)
- [Add a repository host](../gemba/agents/agent_host/forges/README.md)
