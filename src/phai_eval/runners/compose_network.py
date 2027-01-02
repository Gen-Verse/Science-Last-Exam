"""Compose network namespace ownership shared by both Harbor runners."""


def service_network_target(service):
    """Return the sibling service name for ``network_mode: service:<name>``, or None."""
    mode = service.get("network_mode") if isinstance(service, dict) else None
    if isinstance(mode, str) and mode.startswith("service:"):
        return mode.removeprefix("service:")
    return None


def _network_is_internal(document, name):
    network = ((document or {}).get("networks") or {}).get(name)
    return isinstance(network, dict) and network.get("internal") is True


def public_default_owners(document, candidates):
    """Harbor's implicit network owners inherit the authored default network."""
    return [] if _network_is_internal(document, "default") else candidates


def main_network_isolated(document):
    """Whether ``main`` has no route to the host Docker bridge gateway.

    Follows at most one intra-compose ``service:<sibling>`` hop to the owning
    network namespace, then checks for ``network_mode: none`` or exclusively
    ``internal: true`` Compose networks.
    """
    services = (document or {}).get("services") or {}
    main = services.get("main", {})
    if not isinstance(main, dict):
        return False
    target = service_network_target(main)
    owner = services.get(target) if target else main
    if not isinstance(owner, dict):
        return False
    if owner.get("network_mode") == "none":
        return True
    if owner.get("network_mode"):
        return False
    attached = owner.get("networks", ["default"])
    return bool(attached) and all(_network_is_internal(document, name) for name in attached)


def supported_network_mode(name, service, declared, egress):
    if "networks" in service:
        return False
    if service.get("network_mode") == "none":
        return True
    target = service_network_target(service)
    return bool(
        target
        and target not in (name, egress)
        and target in declared
        and service_network_target(declared[target]) is None
    )


def flatten_egress_services(controlled, services):
    # Docker cannot chain namespaces. Join the sidecar directly wherever
    # the authored sibling would have joined that same sidecar.
    owners = set(controlled)
    return [
        *controlled,
        *(
            name
            for name, service in services.items()
            if name not in owners and service_network_target(service) in owners
        ),
    ]
