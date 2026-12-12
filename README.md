<p align="center">
  <img src="assets/banner.svg" width="100%" alt="Mewstellation. A black-and-white cat watches five stars through a telescope.">
</p>

<p align="center">
  <strong>Discover GitHub projects you wouldn't have thought to search for.</strong>
</p>

<p align="center">
  English · <a href="README.zh-CN.md">简体中文</a> · <a href="#install">Install</a> · <a href="#one-real-discovery">Example</a> · <a href="LICENSE">MIT</a>
</p>

Mewstellation is a skill for coding agents. It follows the trail from your GitHub stars to the people and organizations behind those repositories, then checks what they've built or starred lately. Each pick explains how it reached you, why it fits your work, and one thing you could try.

## Install

You'll need **Python 3.9+**, Git, and the [GitHub CLI](https://cli.github.com/) signed in to github.com. The Python scripts use the standard library. Run `gh auth status` to check your account and `gh auth login` if needed.

```sh
gh repo clone GuanZhengPM/Mewstellation && python3 -B Mewstellation/tools/install.py
```

Try this in a fresh Codex session.

> $mewstellation Find six projects I haven't starred yet. Show how you found each one and pick two from outside my usual circle.

The installer uses `$CODEX_HOME/skills` or `~/.codex/skills`. To install from an extracted release into another agent's skills directory, run `python3 -B tools/install.py --skills-dir PATH` from the repository root. Use `--upgrade` to back up and replace an existing copy on supported macOS and Linux filesystems.

## One real discovery

**What can a JavaScript Promise library teach a coding agent about merging patches?**

One scan turned up a developer who had starred [es6-promise](https://github.com/stefanpenner/es6-promise). The library’s owner, [stefanpenner](https://github.com/stefanpenner), had just published [git-mq](https://github.com/stefanpenner/git-mq). At the time it had 92 stars. We found it through that owner alone.

For [agent-merge](https://github.com/GuanZhengPM/agent-merge), an orchestrator that tests patches from multiple agents, the useful idea was failure bisection. Give a queue one broken patch among eight. Compare how many test runs it takes to isolate the failure by testing each patch alone versus splitting a failed batch in half.

The connection came from public activity. The experiment is a suggestion. A star doesn't establish endorsement.

## What gets searched

| Source | What it adds |
| --- | --- |
| People you follow | Recent public projects and stars, with your own projects and stars as context |
| Repository owners | Recent activity from owners of repositories you and your network starred |
| Shared interests | People with overlapping public stars, plus a sample of their recent discoveries |
| Your projects | Searches based on public names, descriptions and related concepts in English and Chinese |
| Outside your circle | GitHub Trending today and this week, plus popular repositories created in the past 7 and 30 days |

The scripts merge duplicate repositories and exclude your own and already-starred projects from recommendations. The agent then checks promising candidates against their public documentation. It can explain a recommendation by tracing it back to a specific star, owner, query or chart.

## Try another question

- “Which small projects did maintainers of my starred repositories publish this week?”
- “Show me a project outside my network that could help me test a long-running coding agent.”
- “Skip the second project for a week. Show me more like the first one.”

Preferences stay on this machine. You can undo feedback. No command stars a repository or follows a user on your behalf.

<details>
<summary>Run the collector directly</summary>

From the repository root, use an empty private output directory. Omit the username to use your current GitHub account.

```sh
python3 -B skills/mewstellation/scripts/discover.py --daily --out "$HOME/.cache/mewstellation-reports/first"
```

Read `discovery.md` for the initial ranking and `evidence.jsonl` for provenance. The CLI produces candidates. The documented review step uses your coding agent. The data collection progress is in English and some reports and help text are in Chinese.

The first scan of a large network can take time. Progress goes to stderr. Completed accounts are checkpointed. Repeating `--daily` reuses eligible results. The default freshness windows are 24 hours for the graph and up to 6 hours for matching supplemental searches. `--force-refresh` requests a full refresh. `--daily` does not schedule anything.

Exit 3 indicates incomplete coverage. Use the available results and check the missing sources. Exit 2 means a required input or prerequisite failed. Avoid concurrent scans of the same account.

</details>

<details>
<summary>Data, limitations and development</summary>

The scripts query GitHub and retain public records. Search terms derived from public project metadata go to GitHub. Your chosen agent can read the resulting reports. Keep reports and the local cache (`$XDG_CACHE_HOME/mewstellation` or `~/.cache/mewstellation`) out of version control. They may contain a detailed social graph and private feedback.

The owner of a repository can be an organization. Public stars may disappear. A creation date doesn't tell you when a private project became public. Similarity and trending are discovery signals. Review licenses and source before using a project.

Run the offline tests with `python3 -B -m unittest discover -s tests`. See the [skill instructions](skills/mewstellation/SKILL.md), [graph reference](skills/mewstellation/references/graph.md) and [evaluation guide](skills/mewstellation/references/evaluation.md) for the exact sampling, feedback and scoring rules.

</details>
