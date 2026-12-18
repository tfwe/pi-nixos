{
  description = "Declarative NixOS config for Raspberry Pi 4 (Stage 0)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    hermes-agent.url = "github:NousResearch/hermes-agent";
    govee-lights = {
      url = "github:tfwe/govee-lights";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    digest-board = {
      url = "github:tfwe/digest-board";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    jobsearch-serve = {
      url = "github:tfwe/jobsearch-serve";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    llm-arbiter = {
      url = "github:tfwe/llm-arbiter";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = { self, nixpkgs, sops-nix, hermes-agent, govee-lights, digest-board, jobsearch-serve, llm-arbiter, ... }@inputs:
    let
      adminPubKeys = [
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHNx18NSj3eSyULkt6szSC8a7Binsdon+SbCf9rOZRc2 carlo@pc"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAsSWCDkWxwQE+oSMKQph1g3dl/iy6Mx4zQCYbae9tun carlo@xps"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJVhCKzgFP32jJSu6WmwXi5WNO0tj5WouoCzr7Basn+b carlo@pc-wsl"
      ];
    in {
      nixosConfigurations.pi-bootstrap = nixpkgs.lib.nixosSystem {
        system = "aarch64-linux";
        modules = [
          "${nixpkgs}/nixos/modules/installer/sd-card/sd-image-aarch64.nix"
          (_: {
            sdImage.compressImage = false;
            networking.hostName = "pi-bootstrap";
            services.openssh = {
              enable = true;
              settings = {
                PasswordAuthentication = false;
                PermitRootLogin = "no";
              };
            };
            users.users.carlo = {
              isNormalUser = true;
              extraGroups = [ "wheel" ];
              openssh.authorizedKeys.keys = adminPubKeys;
            };
            security.sudo.wheelNeedsPassword = false;
            system.stateVersion = "26.11";
          })
        ];
      };

      nixosConfigurations.pi = nixpkgs.lib.nixosSystem {
        system = "aarch64-linux";
        specialArgs = { inherit adminPubKeys inputs; };
        modules = [
          sops-nix.nixosModules.sops
          ./hosts/pi/configuration.nix
          ./modules/memory.nix
          ./modules/wol.nix
          ./modules/hermes.nix
          ./modules/watchdogs.nix
          ./modules/comms.nix
          digest-board.nixosModules.default
          jobsearch-serve.nixosModules.default
          govee-lights.nixosModules.default
          ./modules/govee-lights.nix
          llm-arbiter.nixosModules.default
          ./modules/llm-arbiter.nix
        ];
      };

      devShells.x86_64-linux.default =
        let
          pkgs = nixpkgs.legacyPackages.x86_64-linux;
          testPython = pkgs.python3.withPackages (ps: with ps; [
            pytest
            pytest-asyncio
            pyyaml
            ruamel-yaml
            python-dotenv
            httpx
            requests
            openai
            rich
            prompt-toolkit
            pydantic
            tenacity
            psutil
          ]);
        in pkgs.mkShell {
          packages = with pkgs; [ testPython age sops ssh-to-age nixos-rebuild ruff shellcheck statix mypy ];
          HERMES_AGENT_SRC = "${hermes-agent}";
        };
    };
}
