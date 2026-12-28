{
  lib,
  pkgs,
  cffi,
  hatchling,
  platformdirs,
  pathspec,
  rope,
  pygit2,
  unidiff,
  anyio,
  mcp,
  pygls,
  pyjj ? null,
  aid-models ? null,
  numpy,
  apsw,
  lsprotocol,
  pyright,
  ruff,
  pyrefly,
  tree-sitter,
  tree-sitter-grammars,
  ast-grep-py,
  cacert,
  git,
  pytestCheckHook,
  hypothesis,
  buildPythonPackage,
  python,
  runCommand,
  nixvenv,
  doCheck ? true,
}:
let
  # tree-sitter grammar dylibs carry no install id, so every parser's
  # id is the bare basename "parser"; dyld dedupes by id and the first
  # grammar loaded wins, breaking every other binding on macOS.
  # Rewriting the binding's load command to its own parser's absolute
  # path sidesteps the id collision
  fixup = grammar: binding: dir:
    binding.overrideAttrs (old: {
      nativeBuildInputs = (old.nativeBuildInputs or [ ])
        ++ lib.optionals pkgs.stdenv.hostPlatform.isDarwin [ pkgs.darwin.sigtool ];
      postFixup =
        (old.postFixup or "")
        + lib.optionalString pkgs.stdenv.hostPlatform.isDarwin ''
          for so in $out/${pkgs.python3Packages.python.sitePackages}/${dir}/_binding*.so; do
            install_name_tool -change parser "${grammar}/parser" "$so"
            codesign --force --sign - "$so"
          done
        '';
    });

  binding = name:
    fixup pkgs.tree-sitter-grammars.${name} tree-sitter-grammars.${name} (
      lib.replaceStrings [ "-" ] [ "_" ] name
    );

  # nixpkgs pins svelte to the superseded Himujjal grammar, so the
  # maintained tree-sitter-grammars fork is bound with nixpkgs' own
  # generator instead. The repo ships a pre-generated parser.c, so no
  # generate step (and no tree-sitter-html at build time) is needed.
  #
  # Pinned to the lillecarl fork (bookmark pyedit-pin-2): the upstream
  # grammar rejects valid Svelte 5 such as `{@attach ...}`. Go back to
  # tree-sitter-grammars with a release that parses it.
  svelteGrammar = pkgs.tree-sitter.buildGrammar {
    language = "svelte";
    version = "1.0.2-unstable-2026-12-30";
    src = pkgs.fetchFromGitHub {
      owner = "lillecarl";
      repo = "tree-sitter-svelte";
      rev = "5b5e103d6144a5f56566c1d77945db9d92721534";
      hash = "sha256-J5REs1jjfhu6qd2c8GWnPg22PIsDrUUSHGJhmc2RPeU=";
    };
  };
  svelteBinding = pkgs.python3Packages.callPackage "${pkgs.path}/pkgs/development/python-modules/tree-sitter-grammars" {
    name = "tree-sitter-svelte";
    grammarDrv = svelteGrammar;
  };

  # Pinned to the lillecarl fork (bookmark pyedit-pin-2): the upstream
  # grammar rejects valid CSS such as `@container (width < 720px)`,
  # `@layer a.b` and `url(../a.png)`. Go back to nixpkgs' grammar with a
  # release that parses them.
  cssGrammar = pkgs.tree-sitter.buildGrammar {
    language = "css";
    version = "0.25.0-unstable-2026-12-30";
    src = pkgs.fetchFromGitHub {
      owner = "lillecarl";
      repo = "tree-sitter-css";
      rev = "9b205d8263d667ffce7b6c28108aae5c0823aec9";
      hash = "sha256-Drqj6/9xDVTh9qAnFB7walFFj7x3rrS2cGGwjOib0ks=";
    };
  };
  cssBinding = pkgs.python3Packages.callPackage "${pkgs.path}/pkgs/development/python-modules/tree-sitter-grammars" {
    name = "tree-sitter-css";
    grammarDrv = cssGrammar;
  };

  # tree-sitter-typescript 0.23.2, the latest release, parses TypeScript
  # 5's `export type * from "m"` as an error
  # (tree-sitter/tree-sitter-typescript#348). The patch adds the rule
  # to common/define-grammar.js, so both typescript and tsx are
  # regenerated; generating needs the javascript grammar the repo's
  # package.json pins, linked in as node_modules. Drop this when a
  # release parses it.
  tsJavascriptSrc = pkgs.fetchFromGitHub {
    owner = "tree-sitter";
    repo = "tree-sitter-javascript";
    rev = "v0.23.1";
    hash = "sha256-apgWWYD0XOvH5c3BY7kAF7UYtwPJaEvJzC5aWvJ9YQ8=";
  };
  patchedTsGrammar =
    name:
    (pkgs.tree-sitter-grammars.${name}.override { generate = true; }).overrideAttrs (old: {
      patches = (old.patches or [ ]) ++ [ ./tree-sitter-typescript-export-type-star.patch ];
      preBuild = ''
        export HOME=$TMPDIR
        mkdir -p ../node_modules
        ln -s ${tsJavascriptSrc} ../node_modules/tree-sitter-javascript
      ''
      + (old.preBuild or "");
    });
  patchedTsBinding =
    name:
    let
      grammar = patchedTsGrammar name;
    in
    fixup grammar
      (pkgs.python3Packages.callPackage "${pkgs.path}/pkgs/development/python-modules/tree-sitter-grammars" {
        inherit name;
        grammarDrv = grammar;
      })
      (lib.replaceStrings [ "-" ] [ "_" ] name);

  attrs = {
    pname = "pyedit";
    version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;
    pyproject = true;

    src = lib.cleanSourceWith {
      src = lib.cleanSource ../.;
      filter =
        path: _type:
        let
          base = baseNameOf path;
        in
        !lib.elem base [
          ".git"
          ".jj"
          ".github"
          ".pytest_cache"
          ".venv"
          "__pycache__"
          "dist"
          "result"
          "result-"
          # the Claude Code mod: the package copies it in, the library needs none of it
          "plugin"
        ];
    };

    build-system = [ hatchling ];

    dependencies = [
      cffi
      pathspec
      platformdirs
      rope
      pygit2
      unidiff
      anyio
      mcp
      pygls
      lsprotocol
      tree-sitter
      ast-grep-py
      numpy
      apsw
    ]
    ++ map (name: binding name) [
      # python bindings for every grammar live in the generated
      # tree-sitter-grammars scope; a grammar missing there is bindable
      # with the same generator: callPackage
      # ../development/python-modules/tree-sitter-grammars { inherit
      # name grammarDrv; } against pkgs.tree-sitter-grammars
      #
      # pyjj rides below, not here: no nixpkgs pyjj exists, so the
      # distributor passes its own build through the `pyjj` argument
      # (null excludes it and -r refuses loudly instead)
      "tree-sitter-python"
      "tree-sitter-javascript"
      "tree-sitter-go"
      "tree-sitter-rust"
      "tree-sitter-c"
      "tree-sitter-cpp"
      "tree-sitter-bash"
      "tree-sitter-fish"
      "tree-sitter-markdown"
      "tree-sitter-json"
      "tree-sitter-yaml"
      "tree-sitter-toml"
      "tree-sitter-nix"
      "tree-sitter-ruby"
      "tree-sitter-java"
      "tree-sitter-lua"
      "tree-sitter-zig"
    ]
    ++ map patchedTsBinding [
      "tree-sitter-typescript"
      "tree-sitter-tsx"
    ]
    ++ [
      (fixup svelteGrammar svelteBinding "tree_sitter_svelte")
      (fixup cssGrammar cssBinding "tree_sitter_css")
    ]
    ++ lib.optionals (pyjj != null) [ pyjj ]
    # `pyedit index build` and `search` embed through it; null leaves
    # them out and they refuse loudly. `duplicates` needs only the ref.
    ++ lib.optionals (aid-models != null) [ aid-models ];

    # pygit2 performs TLS setup at import; without certificates to load
    # it fails - same workaround as nixpkgs uses for pygit2's own tests
    env.SSL_CERT_FILE = "${cacert}/etc/ssl/certs/ca-bundle.crt";

    nativeCheckInputs = [
      pytestCheckHook
      pyright
      ruff
      pyrefly
      hypothesis
      git
    ];

    inherit doCheck;
    doInstallCheck = doCheck;
    pythonImportsCheck = [ "pyedit" ];

    # lint and types run after the tests, against the project config in
    # pyproject.toml
    postCheck = ''
      export HOME=$TMPDIR
      ruff check
      ruff format --check
      pyrefly check
    '';

    meta = {
      description = "Scripted multi-file edits with dry-run diffs for AI agents";
      license = lib.licenses.asl20;
      maintainers = [ lib.maintainers.lillecarl ];
      mainProgram = "pyedit";
    };
  };
  library = buildPythonPackage attrs;
  venv = nixvenv {
    inherit python;
    packages = _: [ library ];
    executables = {
      pyedit = null;
    };
  };
in
# the CLI renders its own skill, so SOURCE_SECTION names the
# library's store path
runCommand "pyedit-${attrs.version}"
  {
    inherit (attrs) version meta;
    passthru = { inherit library venv; };
  }
  ''
    mkdir -p $out/bin
    ln -s ${venv}/bin/pyedit $out/bin/pyedit
    $out/bin/pyedit skill $out/share/skills/pyedit/pyedit/SKILL.md
    plugin=$out/share/claude-code/plugins/pyedit-diffs
    mkdir -p $(dirname $plugin)
    cp -r ${lib.cleanSource ../plugin} $plugin
    chmod -R u+w $plugin
    # tests, and the editor types Claude Code writes into a loaded mod
    find $plugin -name '*.test.ts' -delete
    rm -rf $plugin/.claude-plugin/types $plugin/tsconfig.json
  ''
