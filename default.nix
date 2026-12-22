{
  pkgs ? import <nixpkgs> { },
  # A pyjj build means `pyedit -r` works; null (the standalone
  # default) leaves it out and the flag refuses loudly. There is no
  # runtime switch by design, and no nixpkgs pyjj exists, so a null
  # here is honest: distributors pass their own build, or null to
  # exclude it deliberately.
  pyjj ? null,
  # aid-models (Lillecarl/aid, models/package.nix) for `pyedit index
  # build` and `search`; null leaves them refusing, as with pyjj.
  aid-models ? null,
}:
let
  # The interpreter, not the set, so pygls and pyedit see one lsprotocol.
  python = pkgs.python3.override {
    self = python;
    packageOverrides = _: prev: {
      # lsprotocol 2025.0.0 has no structure hook for the optional
      # notebook filter union, so a server advertising notebook sync
      # (`ruff server`) cannot initialize (microsoft/lsprotocol#430).
      # Drop with a release that has microsoft/lsprotocol#466.
      lsprotocol = prev.lsprotocol.overridePythonAttrs (old: {
        patches = (old.patches or [ ]) ++ [
          (pkgs.fetchpatch2 {
            name = "lsprotocol-optional-notebook-filter-hook.patch";
            url = "https://github.com/microsoft/lsprotocol/commit/0160ac6628f658378ec906497a8c8224b2f0e777.patch?full_index=1";
            hash = "sha256-rsWeJykBZGblgmz+JpriAiT/taHjy4So0F9gILNq89E=";
          })
        ];
        # the patch touches packages/python and tests/python; the build
        # runs in packages/python, the only part unpack leaves writable
        prePatch = "cd ../.. && chmod -R u+w tests";
        postPatch = "cd packages/python";
        # nixpkgs disables it for #430, which the patch fixes
        disabledTests = [ ];
      });
      # pygls 2.x from the lillecarl fork (bookmark pyedit-pin-2):
      # openlawlibrary/pygls#675, where stock 2.1.1 hard-codes
      # stderr=PIPE and pyedit passes a file. Drop with a pygls
      # release that has it.
      pygls = prev.pygls.overridePythonAttrs {
        # the fork's suite runs in pygls CI; pyedit's suite drives the
        # real `ruff server` end to end
        doCheck = false;
        src = pkgs.fetchFromGitHub {
          owner = "lillecarl";
          repo = "pygls";
          rev = "a4d35650394f2380b6d2e8891018b418aaa5becd";
          hash = "sha256-GDy6PetGsOrmvUKB59Ed9UrMaAZ7ECrcSkxBNWcheEI=";
        };
      };
    };
  };
  # a real venv instead of nixpkgs' wrapper: sys.executable sees
  # pyedit's packages, which `pyedit.lsp(..., python_path=sys.executable)`
  # relies on, and nothing exports PYTHONPATH to children
  nixvenvSrc = pkgs.fetchFromGitHub {
    owner = "nixidae";
    repo = "nixvenv";
    rev = "edacb28d8100a9d291732329af7295aab78a0387";
    hash = "sha256-VnW8LUMXCy3W+w8or/8VX5IyTnBxSJHx1VgVsSkQ2Yo=";
  };
  inherit ((import nixvenvSrc { inherit pkgs; }).lib) nixvenv;
  build =
    doCheck:
    python.pkgs.callPackage ./pyedit {
      git = pkgs.git;
      inherit pyjj aid-models nixvenv doCheck;
    };
in
rec {
  pyedit = build true;
  pyedit-nocheck = build false;

  shell = pkgs.mkShell {
    packages = [
      pkgs.ruff
      pkgs.pyright
      pkgs.pyrefly
      (python.withPackages (p: [
        p.pytest
        p.hypothesis
        pyedit-nocheck.passthru.library
      ]))
    ];
  };

  # overlay pattern: pyedit resolves to the live ./src tree via a
  # PEP-660 editable install pointing at the repo's src directory
  editable = pkgs.mkShell {
    packages = [
      (python.withPackages (p: [
        p.pytest
        (p.mkPythonEditablePackage {
          pname = "pyedit";
          version = (builtins.fromTOML (builtins.readFile ./pyproject.toml)).project.version;
          root = toString ./src;
          scripts = {
            pyedit = "pyedit.cli:main";
          };
          dependencies = [ ];
        })
      ]))
    ];
  };
}
