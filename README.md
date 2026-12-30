English | [한국어](README.ko.md)

# recheck

[![tests](https://github.com/wer146262/recheck/actions/workflows/tests.yml/badge.svg)](https://github.com/wer146262/recheck/actions/workflows/tests.yml)

When you review an AI coding agent's work **over and over**, recheck hides the parts you have already checked and shows only what changed since.

![The recheck review screen in round 2: three hunks left to review, labelled invalidated, response F1 and newly touched, with one impact warning below and the open finding on the right](docs/review-screen.png)

In this example the agent has just answered a finding (F1). Of the 4 changed hunks, recheck shows 3: one you approved that changed again, the agent's response to F1, and a file it had not touched before. The fourth stays hidden because you approved it and it has not changed, but it gets an impact warning because a function it calls did.

- A change you approved stays hidden as long as its content is the same.
- If an approved place changes again, it comes back to the top as "approval invalidated".
- If the code at a place you flagged has not changed, the finding is marked "unchanged".
- Changes to files you did not ask for are marked separately.

- Findings are pulled automatically from the messages you send to the agent and added to the ledger. (Needs an LLM.)
- A separate model reads only the code and judges whether each finding was really fixed. (Needs an LLM.)

- If approved code is unchanged but a function it calls, or a place that calls it, has changed, you get an "impact warning".
- Everything can be done in a browser screen (`recheck ui`) instead of the terminal.

The same round in the terminal:

![Output of recheck status for the same round: the finding, the three hunks to review with their labels, the impact warning and the hidden approved hunk](docs/terminal.png)

All you need is Python 3.9 or later and git. Without the LLM features there is nothing else to install.

## Install

With [pipx](https://pipx.pypa.io) it is one line.

```bash
pipx install git+https://github.com/wer146262/recheck
```

Without pipx, pip works too. The folder where pip puts the `recheck` command must be on your PATH.

```bash
python3 -m pip install --user git+https://github.com/wer146262/recheck
```

You can also use it without installing. Clone the repository, then link `bin/recheck` into a folder on your PATH.

```bash
git clone https://github.com/wer146262/recheck ~/.local/share/recheck
```

```bash
ln -s ~/.local/share/recheck/bin/recheck ~/.local/bin/recheck
```

Run `recheck --help` to check the install. To update, run `pipx upgrade recheck` or `git -C ~/.local/share/recheck pull`.

## Workflow

```bash
recheck start --goal "fix token check"   # start a session (base: HEAD)
# ... the agent works ...
recheck snap                             # record round 1 (automatic with the hook)
recheck                                  # see what needs review
recheck show                             # read the changes
recheck ok 4b56a 5fa0b                   # approve the hunks you checked
recheck note c6e1c "expiry is not checked"  # add a finding
recheck prompt | pbcopy                  # copy the fix request and give it to the agent
# ... the agent fixes ...
recheck snap                             # record round 2
recheck                                  # only what changed is shown
```

When no hunks and no open findings are left, recheck prints "Review complete". End the session with `recheck end`.

## Commands

| Command | What it does |
|---|---|
| `start [--base COMMIT] [--scope PATH]... [--goal NOTE]` | Start a session. With `--scope`, changes outside those paths are marked "out of scope" |
| `snap [--check]` | Record the current working tree as a new round |
| `status [--all] [--json]` | What needs review this round (plain `recheck` does the same) |
| `ui [--port N] [--no-open]` | Open the review screen in a browser |
| `show [id...]` | Show hunks, or findings such as `F1`. With no id, show the whole queue |
| `ok <id...>` / `ok --file PATH` / `ok --all` | Approve |
| `unok <id...>` | Undo an approval (find ids with `status --all`) |
| `ack <id or name...>` / `ack --all` | Mark impact warnings as checked. Give the id of a hunk that has a warning, or a name shown in the warning (`ack compute_total`) |
| `note <target> <text> [--check 'COMMAND']` | Add a finding. The target is a hunk id, `path:line-line`, `path`, or `-` (the whole change) |
| `findings` | List all findings |
| `resolve` / `reopen` / `drop <F number...>` | Resolve, reopen or remove findings |
| `check` | Run the check commands attached to findings. A pass resolves the finding; a resolved finding that fails is reopened |
| `prompt [--all]` | Print a fix request built from the open findings. Findings the AI judged as fixed are included only with `--all` |
| `extract ["message"]` | Pull findings out of a message. With no message, process the messages the hook has collected |
| `judge [F number...] [--force]` | Ask a separate model whether the open findings were fixed |
| `inbox` | Messages received by the hook and their processing state |
| `config [key] [value]` | Show or change settings (`llm`, `model`, `cmd`, `auto`) |
| `end` | End the session (deletes the snapshot refs) |
| `hook install [--dir folder]` / `hook print` | Install the Claude Code hooks (in the repository, or in another folder) / only print the settings |

Put `-C PATH` before any command to run it in the repository at that folder, for example `recheck -C ~/work/app status`. `recheck --version` prints the installed version.

## Language

Command output and the review screen come in English and Korean. recheck uses Korean when your locale (`LC_ALL`, `LC_MESSAGES`, `LANG`) or, on macOS, your system language is Korean, and English otherwise.

To choose yourself, put `--lang en` or `--lang ko` before the command, or set `RECHECK_LANG` to make it stick.

```bash
recheck --lang ko status
```

```bash
export RECHECK_LANG=en
```

The fix request from `recheck prompt` and the instructions sent to the LLM follow the same language, so the judge's reasons come back in it too.

## Labels

Each hunk in the queue carries one of these labels.

| Label | Meaning |
|---|---|
| `invalidated` | An approved hunk changed again after the previous round |
| `response F1` | The flagged place, including 3 lines before and after, changed |
| `out of scope` | A file outside `--scope` changed |
| `newly touched` | The file was not in earlier rounds and no finding refers to it |
| `new` | A change seen for the first time |
| `unreviewed` | Present since an earlier round but not approved yet |

Each finding is shown as one of `new`, `changed`, `unchanged`, `check failed` or `resolved`. In a round where the judge ran, the model's verdict and reason are shown with it, as in `changed · AI: fixed`. `[auto]` marks a finding that was extracted automatically from a message.

## Impact warnings

Even when an approved hunk is unchanged, `status` and the review screen warn you if related code changed **after** you approved it.

| Warning | Meaning |
|---|---|
| `dependency changed` | The definition of a name the approved code uses (function, class, constant) changed or was removed after the approval |
| `caller changed` | A line that uses a function the approved code defines or modifies was added or changed after the approval |

```text
1 impact warning (approved code is unchanged but related code changed. After checking: `recheck ack <id or name>`)
  dependency changed: the definition of `compute_total` (pricing.py:1) changed after approval
      approved hunks: 6c2db cart.py:5-6
```

Here `cart.py` was approved in an earlier round and has not changed, but `compute_total`, which it calls, got a new definition afterwards.

- Warnings with the same cause are grouped into one, with the affected approved hunks listed under it.
- A warning does not invalidate the approval. Read the approved code again and, if it is fine, clear the warning with `recheck ack`.
- A warning you cleared comes back if the change that caused it changes again.
- Changes you saw in the same round do not produce warnings, because they were already on screen when you approved.

There is no parser per language. recheck guesses from names and indentation, and recognises the common definition forms of Python, JavaScript/TypeScript, Go, Rust, Java, Kotlin and the C family. Matching on names alone gives far too many warnings, so two pieces of code count as related only in these cases.

- A link to another file counts only if the using file mentions the module name of the defining file. (For `index`-like files, the folder name.)
- If the using file has its own declaration of the same name, the use is taken to refer to that one.
- In JavaScript/TypeScript, a name that is not exported is never linked to another file.
- Words inside strings and comments, and local variables inside functions, are ignored.
- Changing one line inside a definition longer than 60 lines does not count as changing that definition.
- Test files are never the cause or the target of a warning.

## Review screen

```bash
recheck ui
```

The review screen opens in your browser. Press Ctrl+C in the terminal to stop it.

- The left side shows the hunks to review (the change with 3 lines before and after), impact warnings, reverted approvals and approved hunks. The right side lists the findings.
- Each hunk has an approve button and a finding button. When a file has several hunks, the button in the file header approves them all at once. Keys: `j`/`k` to move, `a` to approve, `n` to add a finding.
- Clicking a file location in an impact warning jumps to the code of that approved hunk.
- The buttons at the top record a new round, run the AI judge (when an LLM is ready) and copy the fix request.
- The screen refreshes itself when the hook records a round or a background judge finishes.
- You cannot attach or run check commands (`--check`) from the screen. Use `note --check` and `check` in the terminal.

The server accepts connections only from this computer (127.0.0.1) and needs a token that is created anew on each run. After restarting the server, reload any page that was open.

## LLM features (automatic findings, fix judging)

### Setup

One of the following is enough. `recheck config` shows which one is in use.

| Backend | Setup | Notes |
|---|---|---|
| `cli` | Install the Claude Code CLI (the `claude` command must be on PATH) | Uses your existing Claude Code login |
| `api` | `pip install anthropic`, then sign in | Uses the official Anthropic SDK. Billed to your Claude Console organization |
| `cmd` | `recheck config cmd '<command>'` | Any command that reads the prompt on standard input and prints JSON |

Signing in for the `api` backend:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

- The default model is `claude-opus-5-6`. Change it with `recheck config model <id>`. This model needs 30-day data retention, so organizations with zero data retention (ZDR) should switch to `claude-opus-5-5`.
- With the `api` backend, `fallbacks` is turned on: if the model refuses a request, the server runs it again on a fallback model.
- The code diff and the messages you sent to the agent are sent to the model behind the backend you chose.

### Automatic findings

Send fix requests to the agent as usual. recheck picks out only the "findings about code that is already written" and adds them to the ledger. New feature requests and questions are left out.

```bash
recheck extract "check_token does not look at the expiry. Move 3600 into a constant."
```

With the hook installed this happens for every message you send. Remove a wrong finding with `recheck drop F<number>`. Pasting a request made by `recheck prompt` does not add the same findings twice.

### Fix judging

```bash
recheck judge
```

For each open finding, the model gets the diff since the round in which the finding was added, plus the current code, and is asked whether the finding is fixed. It does not get the explanation written by the agent that made the change. The result is stored in the ledger as `fixed`, `not fixed` or `unclear`, with a sentence giving the reason.

- A verdict does not change the state of a finding. After checking, confirm with `recheck resolve F<number>`.
- The whole diff is considered, so a fix made somewhere other than the flagged place is judged too.
- If the diff is longer than 60,000 characters, it is cut down starting with the files the finding refers to, and the reason notes that only part was seen.
- A verdict is valid only for its round. A new round is judged again.

## Claude Code integration

Run this once in the repository you review. After that a round is recorded every time the agent finishes a response.

```bash
recheck hook install
```

It adds two hooks to `.claude/settings.local.json` and lists that file in `.git/info/exclude` so it does not show up as a change to review. Without a session, the hooks do nothing and leave nothing behind.

**Install where your sessions start.** Claude Code reads this file only from the folder a session starts in. If you start Claude Code in a parent folder and let the agent `cd` into the repository, the hooks in the repository are never loaded and no round is recorded. Install them in that folder as well:

```bash
recheck hook install --dir ..            # the folder you start Claude Code in
```

A round is recorded when the agent finishes a response while its working directory is inside the repository. If a running session does not pick the hooks up, start a new one.

| Hook | What it does |
|---|---|
| Stop | Records a new round. If an LLM is ready, judges the open findings in the background |
| UserPromptSubmit | Stores the message you sent in the ledger. If an LLM is ready, extracts findings in the background |

Background work never makes the agent wait, and its log goes to `.git/recheck/worker.log`. Automatic runs use tokens; turn them off with `recheck config auto off`. Messages are still collected, and you can run `recheck extract` and `recheck judge` yourself.

## How it works

- **Snapshots**: the whole working tree is recorded to `refs/recheck/<session>/<round>` through a temporary index. The commit history, the index and your working files are not touched.
- **What an approval is tied to**: "which lines of the base commit were replaced with what content". The base is fixed for the session, so an approval survives code moving up or down and is invalidated automatically when the content changes.
- **Ledger**: `.git/recheck/ledger.db` (SQLite). No files are created in the working folder.

## Limits

- The unit is a git diff hunk, not a function. If a line next to an approved hunk changes, the two merge into one and the whole thing becomes "approval invalidated".
- "Unchanged" means the 3 lines before and after the flagged place did not change. A finding fixed by a change elsewhere still shows as "unchanged".
- Impact warnings are guesses. They miss: names imported under another name (`import x as y`, `import * as u`), dynamic calls, changes to other lines inside the same function as the approved code (those appear in the queue on their own), common names (`get`, `run`, `data` and the like), and the boundaries of strings and comments that span several lines. No warning does not mean the change is safe, so attaching tests with `--check` is still the safer choice.
- The rules for impact warnings were tuned on the real history of a single TypeScript/JavaScript repository. Other languages and code styles may get more or fewer warnings.
- Files listed in `.gitignore` are not tracked. A renamed file appears as a deletion and an addition.
- Automatic extraction can add things that are not findings or miss real ones, and the judge can be wrong. Both assume a person makes the final call.
- If the judge is the same model as the agent, it may share the agent's blind spots. Setting a different model with `recheck config model` is recommended.

## Tests

```bash
python3 -m unittest discover -s tests
```

## Feedback and license

If recheck helped you, please star the repository. Report problems and wrong behavior in [Issues](https://github.com/wer146262/recheck/issues).

MIT License. See [LICENSE](LICENSE) for the full text.
