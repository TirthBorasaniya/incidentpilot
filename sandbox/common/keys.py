"""Redis key names and feature layout shared by the sandbox services."""

# ============= Redis keys =============

FEATURE_KEY_TEMPLATE = "features:{entity_id}"
FEATURES_LAST_UPDATE_KEY = "sandbox:features:last_update_ts"
RECENT_INPUTS_KEY = "sandbox:recent_inputs"
RETRAIN_PAUSED_KEY = "sandbox:retrain:paused"
DRIFT_PAUSED_KEY = "sandbox:drift:paused"
TRAFFIC_RATE_MULTIPLIER_KEY = "sandbox:traffic:rate_multiplier"
TRAFFIC_SHIFT_SIGMA_KEY = "sandbox:traffic:shift_sigma"

# ============= Feature layout =============

ENTITY_COUNT = 1000
REQUEST_FEATURES_LIST = ["r0", "r1", "r2", "r3"]
STORED_FEATURES_LIST = ["s0", "s1", "s2", "s3"]
MODEL_FEATURES_LIST = REQUEST_FEATURES_LIST + STORED_FEATURES_LIST
RECENT_INPUTS_MAX = 2000
