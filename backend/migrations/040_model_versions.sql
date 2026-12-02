-- Per blend + drum model versions: cutoff candidates, temporal acceptance,
-- explicit switch / rollback and the version pinned by each roast at intake.
CREATE TABLE model_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_code text NOT NULL UNIQUE,
    blend_code text NOT NULL REFERENCES blends(code),
    roaster text NOT NULL CHECK (roaster IN ('drum-a', 'drum-b')),
    cutoff_day date NOT NULL,
    status text NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate', 'active', 'retired', 'rejected', 'rolled_back')),
    passed boolean NOT NULL DEFAULT false,
    calibration_line double precision NOT NULL DEFAULT 0.70
        CHECK (calibration_line BETWEEN 0 AND 1),
    training_count integer NOT NULL DEFAULT 0 CHECK (training_count >= 0),
    training_days jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(training_days) = 'array'),
    training_last_day date,
    reference_sha256 text,
    training_reference_codes jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(training_reference_codes) = 'array'),
    validation_count integer NOT NULL DEFAULT 0 CHECK (validation_count >= 0),
    validation_days jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(validation_days) = 'array'),
    validation_balanced_accuracy double precision
        CHECK (validation_balanced_accuracy IS NULL OR validation_balanced_accuracy BETWEEN 0 AND 1),
    validation_detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(validation_detail) = 'object'),
    replaces_id bigint REFERENCES model_versions(id),
    created_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_by bigint REFERENCES users(id),
    activated_at timestamptz,
    rolled_back_at timestamptz,
    UNIQUE (blend_code, roaster, cutoff_day, version_code)
);
CREATE INDEX model_versions_scope ON model_versions(blend_code, roaster, status, id DESC);
-- At most one effective version per blend and drum.
CREATE UNIQUE INDEX one_active_model_per_scope
    ON model_versions(blend_code, roaster) WHERE status = 'active';

-- The version effective when the roast order was registered ("接单时生效").
ALTER TABLE roast_batches
    ADD COLUMN pinned_model_version_id bigint REFERENCES model_versions(id);
CREATE INDEX roast_batches_pinned_model ON roast_batches(pinned_model_version_id);

-- Every sealed score keeps the actual model version / reference selection it used.
ALTER TABLE roast_scores
    ADD COLUMN model_version_id bigint REFERENCES model_versions(id),
    ADD COLUMN model_version_code text;
CREATE INDEX roast_scores_model_version ON roast_scores(model_version_id);
