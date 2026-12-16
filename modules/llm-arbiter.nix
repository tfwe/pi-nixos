{ config, ... }:

{
  sops.secrets = {
    strata_arbiter_tailscale_ip = { };
    arbiter_hopscotch_api_key = { };
    arbiter_openrouter_api_key = { };
    arbiter_control_token = { };
  };

  sops.templates."llm-arbiter.env" = {
    owner = "llm-arbiter";
    group = "llm-arbiter";
    mode = "0400";
    content = ''
      ARBITER_BIND_HOSTS=127.0.0.1,${config.sops.placeholder.pi_tailscale_ip}
      ARBITER_WORKER_URL=http://${config.sops.placeholder.strata_arbiter_tailscale_ip}:8081
      ARBITER_WOL_ENABLED=true
      ARBITER_WOL_MAC=${config.sops.placeholder.pc_mac}
      ARBITER_WOL_BROADCAST=${config.sops.placeholder.pc_broadcast}
      ARBITER_WOL_SLEEP_ON_IDLE=true
      ARBITER_CONTROL_TOKEN=${config.sops.placeholder.arbiter_control_token}
      HOPSCOTCH_API_KEY=${config.sops.placeholder.arbiter_hopscotch_api_key}
      OPENROUTER_API_KEY=${config.sops.placeholder.arbiter_openrouter_api_key}
    '';
  };

  services.llm-arbiter = {
    enable = true;
    port = 8081;
    role = "gateway";
    environmentFile = config.sops.templates."llm-arbiter.env".path;
  };
}
