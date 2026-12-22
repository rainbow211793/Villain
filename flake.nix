{
  description = "Nix Flake";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      forAllSystems = nixpkgs.lib.genAttrs [
        "x86_64-linux"
      ];
      pythonEnv =
        pkgs:
        pkgs.python3.withPackages (
          ps: with ps; [
            discordpy
            python-dotenv
          ]
        );
    in
    {
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = [ (pythonEnv pkgs) ];
          };
        }
      );
    };
}
