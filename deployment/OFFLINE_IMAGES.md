# Offline image / model sourcing (air-gap playbook)

Nothing on this workbench is fetched over the internet at runtime. Anything new —
a Keycloak image, a larger Ollama model — must be carried in physically. Steps
below assume a second, internet-connected machine.

## 1. Keycloak image (unblocks roadmap items 6, 7, 11, 12)

On the **online** machine, pin the same version the compose file expects
(`quay.io/keycloak/keycloak:26.1` unless you change `deployment/compose.yaml`):

```sh
docker pull quay.io/keycloak/keycloak:26.1
docker save -o keycloak-26.1.tar quay.io/keycloak/keycloak:26.1
```

Copy `keycloak-26.1.tar` to this box (USB), then:

```sh
docker load -i keycloak-26.1.tar
docker images | grep keycloak        # confirm the tag matches compose
```

If the loaded tag differs from `quay.io/keycloak/keycloak:26.1`, either edit
`deployment/compose.yaml` to match or retag:

```sh
docker tag <loaded-image> quay.io/keycloak/keycloak:26.1
```

Then start only Keycloak (the postgres/neo4j containers keep running as today):

```sh
docker compose -f deployment/compose.yaml up -d keycloak
./deployment/keycloak/provision.sh   # realm + client + roles + demo users
```

`KC_DB=dev-mem` in the compose makes the realm ephemeral — fine for the
disposable-realm tests (item 12); switch to a Postgres DB for anything that
must survive restarts.

## 2. Larger model for the general role / graphiti (items 15, 16)

The router already assigns models per role via `router/models.json` +
`router/connections.json`; this box only needs the model *file* present in
Ollama. On the online machine, download a GGUF (e.g. `qwen2.5:14b-instruct-q4`),
copy it over, then create the model locally with a `Modelfile`:

```
FROM ./qwen2.5-14b-instruct-q4.gguf
```

```sh
ollama create qwen2.5:14b -f Modelfile
ollama list
```

Then flip the router's general role (and `GRAPH_BUILD_MODE=graphiti`) to the new
model id — both are config changes, not code.

## 3. Rule of thumb

`docker pull`, `docker save`, `docker load`, and `ollama create` from a carried
GGUF are the only supported ways to add images/models here. Never attempt a
network pull from this machine; the egress guard (OPAL_EGRESS_ENABLED,
`agent/agent_egress.py`) exists to catch exactly that mistake.
