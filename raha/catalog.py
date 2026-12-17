"""Typed operation catalog, diagnosis labels and the proposal schema.

Reasoners never receive a shell or credentials; they can only name an
operation from this catalog.  The schema is used for constrained decoding and
is re-validated by the guard.
"""

DIAGNOSES = ["cpu_contention", "memory_pressure", "storage_exhaustion", "process_crash",
             "dependency_unavailable", "packet_path_degradation", "config_drift",
             "compound", "unknown"]

MANAGED = ["sensor_agent", "actuator_bridge", "broker_primary", "broker_secondary"]

# op -> metadata.  class is used by the policy; rollback names the compensating op.
OPS = {
    "restart_service": {"class": "restart", "targets": MANAGED, "reversible": True, "rollback": None,
                        "desc": "restart a managed service (target = service name)"},
    "restore_config": {"class": "config", "targets": ["sensor_agent", "actuator_bridge"],
                       "reversible": True, "rollback": "restore_config_pre",
                       "desc": "restore the service's last-known-good configuration and restart it"},
    "failover_endpoint": {"class": "config", "targets": ["sensor_agent"], "reversible": True,
                          "rollback": "failover_back",
                          "desc": "switch the service's broker connection to the secondary broker and restart it"},
    "renice_process": {"class": "priority", "targets": "pid", "reversible": True, "rollback": "renice_back",
                       "desc": "lower the CPU priority of a non-managed process (target = pid:N)"},
    "terminate_process": {"class": "terminate", "targets": "pid", "reversible": False, "rollback": None,
                          "desc": "terminate a non-managed, non-protected process (target = pid:N)"},
    "purge_rotated_logs": {"class": "storage", "targets": ["sensor_agent", "actuator_bridge"],
                           "reversible": False, "rollback": None,
                           "desc": "delete rotated log files (*.log.N) and restart the service if it is stopped"},
    "clean_tmp": {"class": "storage", "targets": ["sensor_agent"], "reversible": False, "rollback": None,
                  "desc": "delete files in the data tmp/ directory and restart the service if it is stopped"},
    "request_operator": {"class": "handoff", "targets": ["operator"], "reversible": True, "rollback": None,
                         "desc": "no mutation; hand the incident to an operator"},
}

MUTATING = [o for o in OPS if o != "request_operator"]


def proposal_schema():
    return {
        "type": "object",
        "properties": {
            "diagnosis": {"type": "string", "enum": DIAGNOSES},
            "operation": {"type": "string", "enum": list(OPS)},
            "target": {"anyOf": [{"type": "string", "enum": MANAGED + ["operator"]},
                                 {"type": "string", "pattern": "^pid:[0-9]{1,7}$"}]},
            "cited_observations": {"type": "array", "items": {"type": "string", "pattern": "^O[0-9]{1,2}$"},
                                   "minItems": 1, "maxItems": 3},
        },
        "required": ["diagnosis", "operation", "target", "cited_observations"],
    }


def catalog_text():
    lines = []
    for op, m in OPS.items():
        tg = "pid:N" if m["targets"] == "pid" else " | ".join(m["targets"])
        lines.append(f"- {op} (target: {tg}): {m['desc']}")
    return "\n".join(lines)
