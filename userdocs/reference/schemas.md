# Schemas

The YAML files toolbase reads and writes. User files (`serve.yaml`, loadouts)
are usually managed by the CLI; the author file (`toolkit.yaml`) you write by
hand.

## `serve.yaml`

User: `~/.toolbase/serve.yaml`. Project: `<repo>/.toolbase/serve.yaml`.

```yaml
default:
  loadout: paper            # the active loadout
  bare: false               # true = serve <tool> instead of <toolkit>__<tool>
  disabled:                 # absolute blocklist, on top of any loadout
    toolkits: [legacy]      # never serve these toolkits
    tools: [calc__noisy]    # never serve these tools (qualified)
```

With `bare: true` (or `tb serve --bare`) tools are advertised un-namespaced;
a name exposed by two toolkits stays qualified (both remain callable) with a
warning, while the rest are served bare.

## Loadout

One file per loadout: `<scope>/.toolbase/loadouts/<name>.yaml`.

```yaml
toolkits:
  calculator:
    bundles: [basic, scientific]   # allowlist by bundle
    tools:
      enabled: [factorial]         # additive per-tool allowlist
      disabled: [log]              # subtracted last
    skills:
      enabled: [using-the-basics]  # authoritative skill list
      disabled: [matrix-tricks]    # subtracted last
  units: {}                        # whole toolkit (no curation)
```

Rules: a toolkit with neither `bundles` nor `tools.enabled` serves whole; set
either to switch to an allowlist (their union); `tools.disabled` always
subtracts.

`skills` has the same shape and the opposite default: no `skills` block
surfaces every skill, `skills.enabled` pins the set exactly (`[]` means none),
and `skills.disabled` subtracts last. Names in every list are unqualified —
`log`, not `calculator__log`. Skills are materialized by `tb connect` rather
than served by `tb serve`, so a change to `skills` applies on the next connect.

## `toolkit.yaml` (authors)

```yaml
name: calculator
version: 1.4.0
description: A small calculator toolkit.
author: Ada Lovelace
# optional: email, license (default MIT), homepage, category, keywords,
# python_version (default 3.11), expected_toolkits

config:                      # optional — values users fill in
  - name: cas_path
    type: path               # string | secret | path | integer | float | boolean | choice
    description: Path to a computer-algebra backend.
    required: true
    # default: ...           # optional; path/string types support
                             # ${CWD} and ${PROJECT_ROOT} (expanded at serve time)
    # options: [...]         # choice only (>= 2)

bundles:                     # optional — named groups
  basic: {}
  scientific:
    description: Fits and plots.   # optional — one line on what the bundle is for
    deps: [numpy>=2.0]       # pip-installed when this bundle is selected
  symbolic:
    requires: [cas_path]     # hidden until this config key is set
    deps: [sympy>=1.14]      # `requires:` and `deps:` can combine

tools:
  - name: add
    function: tools.basic.add        # dotted path to the @define_tool function
    description: Add two numbers.
    bundle: basic
  - name: solve
    function: tools.symbolic.solve
    bundle: symbolic
  - name: simplify
    function: tools.symbolic.simplify
    bundle: [basic, symbolic]        # list form: tool belongs to both bundles
  - name: SolveEquationTool
    module: tools.symbolic.solver
    display_name: solve_equation     # optional — what the agent sees
    bundle: symbolic

setup_script: true           # optional — set when shipping a setup.py
```

A tool's `bundle` accepts either a single name (`bundle: basic`) or a list
(`bundle: [basic, symbolic]`); each member must name a declared bundle. A
multi-bundle tool is served if any of its bundles is available. A bundle's
`requires` keys must exist in `config`. `tb ingest` generates this `tools:`
list from your code. See [Authoring](../authoring/overview.md).

A tool's `display_name` is optional. When set, it overrides what the agent
sees on the MCP wire (after the orchestrator's `<toolkit>__` prefix). When
absent, the default is the Python class name with a trailing `Tool` suffix
stripped (PascalCase preserved) — so `SolveEquationTool` advertises as
`<toolkit>__SolveEquation`. Use `display_name` when the class name isn't
agent-friendly; the orchestrator uses the same resolution for bundle
filtering so the two layers always agree.

### `environment` — running in a container

By default a toolkit gets a venv (or a conda env when its Python differs from
the one running `tb`). A toolkit can also offer an image to run in:

```yaml
environment:
  container:
    image: ghcr.io/owner/mytoolkit-env:1.0.0   # tag or @sha256 digest
    python: python3                            # interpreter inside the image (default)
  # type: container                            # install in the image by default
```

With only the `container:` block, the image is an option: `tb install` still
builds a venv, and `tb install --container` installs into the image. Adding
`type: container` makes the image how the toolkit installs, for a toolkit
that cannot run any other way.

The image is the environment: it must provide Python 3.12+ with the toolkit's
dependencies, `orchestral-ai` and `mcp`, plus any external software the tools
call. Toolbase never installs into an image, so `bundles.*.deps` are not
installed for a container toolkit — put them in the image. The toolkit's code,
`skills/` and `toolkit.yaml` still come from the toolkit itself and are
mounted read-only at serve.

`tb install` pulls the image with the first runtime found on PATH (`podman`,
`docker`, `apptainer`, `singularity`; set `TOOLBASE_CONTAINER_RUNTIME` to
choose), checks that it can host a toolkit, and pins what it pulled: the
repository digest for Docker/Podman, a `.sif` file in the cache slot for
Apptainer. A moved tag never changes an installed toolkit.

At serve the toolkit runs inside the image. The project directory, the
toolkit, the logs directory and any path-typed config value that exists on
the host are mounted at the same absolute path inside, so paths mean the same
thing on both sides. Add more mounts (cluster scratch or project filesystems)
with `TOOLBASE_CONTAINER_BINDS=/scratch,/project:ro`. Only toolbase's own
variables reach the container; inside it, `TOOLBASE_CONTAINER_RUNTIME` and
`TOOLBASE_CONTAINER_IMAGE` name the runtime and image (e.g. to wrap a batch
job's payload in `apptainer exec`).

An image can configure its toolkit by shipping `/etc/toolbase/config.yaml`, a
flat mapping of the toolkit's `config:` keys to values valid inside the image:

```yaml
# /etc/toolbase/config.yaml, inside the image
sometool_path: /opt/sometool
```

`tb install` reads it and records it with the install. It is the lowest config
layer: values in the user, project or private layer win, so a user can still
point a key elsewhere. Install does not prompt for a key the image provides,
a `path` value from the image is not checked for existence on the host (it
describes the image), and bundles whose `requires:` it satisfies are
available. `tb config show` marks these values `# from image`.

`tb install <toolkit> --image REF` installs a different image than the one
the toolkit declares, e.g. a locally built variant that adds software the
published image cannot carry. It is pulled, checked, pinned and read for
config the same way.

`tb exec <toolkit> -- <command>` and `tb shell <toolkit>` run a command or an
interactive shell in the image with the same mounts, `HOME` and environment
as the toolkit's tools: for one-time setup a program in the image needs, for
debugging, or to use a program the image ships without installing it on the
host.

Only the `container:` block selects a container. A bare `Dockerfile` or
`docker_required: true` is still refused at install, as before.
