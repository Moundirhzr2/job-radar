-- Job Radar : schéma PostgreSQL (PostGIS + pgvector).
-- Les positions sont en geography(Point, 4326) : les distances se calculent en mètres sur le
-- globe, ce qui permet la question du radar : « tout ce qui est à moins de X km d'ici ».

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS unaccent;

-- Recherche plein texte française insensible aux accents : « developpeur » trouve « développeur ».
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'fr_unaccent') THEN
        CREATE TEXT SEARCH CONFIGURATION fr_unaccent (COPY = french);
        ALTER TEXT SEARCH CONFIGURATION fr_unaccent
            ALTER MAPPING FOR hword, hword_part, word WITH unaccent, french_stem;
    END IF;
END
$$;

-- Une entreprise (unité légale). Le SIREN vient du registre public quand il est connu.
CREATE TABLE IF NOT EXISTS companies (
    id               bigserial PRIMARY KEY,
    siren            text UNIQUE,
    name             text NOT NULL,
    naf_code         text,                 -- activité principale (nomenclature INSEE)
    naf_section      text,                 -- section d'activité (J = information et communication)
    headcount_range  text,                 -- tranche d'effectif salarié (code INSEE)
    category         text,                 -- PME, ETI, GE
    website          text,
    careers_url      text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- Un établissement : un lieu physique d'une entreprise. C'est lui qui est placé sur la carte.
CREATE TABLE IF NOT EXISTS establishments (
    siret         text PRIMARY KEY,
    company_id    bigint NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
    address       text,
    postal_code   text,
    city          text,
    location      geography(Point, 4326),
    opened_on     date,                    -- un établissement récent est un signal d'embauche
    is_head_office boolean NOT NULL DEFAULT false,
    headcount_range text
);
CREATE INDEX IF NOT EXISTS establishments_location ON establishments USING gist (location);

-- Les offres, toutes sources confondues, dans un format commun.
CREATE TABLE IF NOT EXISTS offers (
    id               bigserial PRIMARY KEY,
    source           text NOT NULL,        -- france_travail, careers:jsonld, ats:lever, ...
    source_id        text NOT NULL,
    url              text NOT NULL,        -- la page d'origine : on postule toujours à la source
    title            text NOT NULL,
    company_id       bigint REFERENCES companies (id) ON DELETE SET NULL,
    company_name     text NOT NULL DEFAULT '',
    description      text NOT NULL DEFAULT '',
    kinds            text[] NOT NULL,
    employment_types text[] NOT NULL DEFAULT '{}',
    city             text NOT NULL DEFAULT '',
    postal_code      text NOT NULL DEFAULT '',
    country          text NOT NULL DEFAULT '',
    location         geography(Point, 4326),
    location_precision text NOT NULL DEFAULT '',  -- exact | town (centre de la commune)
    remote           boolean,
    published_at     timestamptz,
    valid_through    timestamptz,
    contact          text NOT NULL DEFAULT '',  -- publié par l'employeur dans l'offre
    weekly_hours     real,                 -- heures par semaine (la plus basse d'une fourchette)
    closed_at        timestamptz,          -- l'offre n'est plus en ligne à la source
    first_seen       timestamptz NOT NULL DEFAULT now(),
    last_seen        timestamptz NOT NULL DEFAULT now(),  -- l'offre a disparu si last_seen stagne
    content_hash     text NOT NULL,
    embedding        vector(1024),
    -- Le titre pèse plus que l'entreprise, qui pèse plus que la description.
    tsv              tsvector GENERATED ALWAYS AS (
                         setweight(to_tsvector('fr_unaccent'::regconfig, title), 'A') ||
                         setweight(to_tsvector('fr_unaccent'::regconfig, company_name), 'B') ||
                         setweight(to_tsvector('fr_unaccent'::regconfig, description), 'C')
                     ) STORED,
    UNIQUE (source, source_id),
    CHECK (kinds <@ ARRAY['internship', 'apprenticeship', 'student_job', 'job']
           AND cardinality(kinds) > 0)
);
-- Bases créées avant ces colonnes.
ALTER TABLE offers ADD COLUMN IF NOT EXISTS weekly_hours real;
ALTER TABLE offers ADD COLUMN IF NOT EXISTS closed_at timestamptz;
CREATE INDEX IF NOT EXISTS offers_location ON offers USING gist (location);
CREATE INDEX IF NOT EXISTS offers_kinds ON offers USING gin (kinds);
CREATE INDEX IF NOT EXISTS offers_embedding ON offers USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS offers_tsv ON offers USING gin (tsv);

-- Ce qui montre qu'une école publie l'offre pour sa propre formation ('' : rien), pour la version
-- lue de l'offre. Une table à part : modifier offers réécrirait à chaque fois l'index vectoriel.
CREATE TABLE IF NOT EXISTS offer_schools (
    offer_id     bigint PRIMARY KEY REFERENCES offers (id) ON DELETE CASCADE,
    content_hash text NOT NULL,
    clue         text NOT NULL
);

-- Adéquation profil / offre calculée par Claude, gardée pour ne pas la payer deux fois. Elle
-- vaut pour une version de l'offre et une version du profil : le profil lui-même n'est jamais
-- stocké ici, seulement son empreinte.
CREATE TABLE IF NOT EXISTS offer_fits (
    offer_id      bigint NOT NULL REFERENCES offers (id) ON DELETE CASCADE,
    offer_hash    text NOT NULL,
    profile_hash  text NOT NULL,
    model         text NOT NULL,
    lang          text NOT NULL DEFAULT 'fr',  -- langue dans laquelle l'analyse est écrite
    result        jsonb NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (offer_id, offer_hash, profile_hash, model, lang)
);
-- Bases créées avant la version anglaise : la langue entre dans la clé.
ALTER TABLE offer_fits ADD COLUMN IF NOT EXISTS lang text NOT NULL DEFAULT 'fr';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
        WHERE i.indrelid = 'offer_fits'::regclass AND i.indisprimary AND a.attname = 'lang'
    ) THEN
        ALTER TABLE offer_fits DROP CONSTRAINT offer_fits_pkey;
        ALTER TABLE offer_fits ADD PRIMARY KEY (offer_id, offer_hash, profile_hash, model, lang);
    END IF;
END $$;

-- Potentiel d'embauche d'un établissement pour un métier (France Travail - La Bonne Boîte).
CREATE TABLE IF NOT EXISTS hiring_potential (
    siret              text NOT NULL REFERENCES establishments (siret) ON DELETE CASCADE,
    rome               text NOT NULL,          -- code métier ROME
    score              double precision NOT NULL,
    is_high_potential  boolean NOT NULL DEFAULT false,
    accepts_email      boolean NOT NULL DEFAULT false,  -- candidature spontanée par e-mail acceptée
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (siret, rome)
);
-- La bonne alternance ajoute les établissements qui prennent des alternants sans offre publiée :
-- pas de score, mais un lien pour leur envoyer une candidature spontanée.
ALTER TABLE hiring_potential ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'la_bonne_boite';
ALTER TABLE hiring_potential ADD COLUMN IF NOT EXISTS apply_url text;

-- Les flux publics de logiciels de recrutement détectés sur les pages carrières.
CREATE TABLE IF NOT EXISTS ats_boards (
    id            bigserial PRIMARY KEY,
    company_id    bigint REFERENCES companies (id) ON DELETE CASCADE,
    provider      text NOT NULL,
    identifier    text NOT NULL,
    region        text NOT NULL DEFAULT '',
    last_checked  timestamptz,
    UNIQUE (provider, identifier, region)
);

-- Le chemin vers la source. Seulement ce que l'entreprise publie elle-même (offre, site) ou
-- ce qui est public par la loi (registre des entreprises) : jamais d'adresse personnelle
-- collectée ou devinée. source_url permet de toujours montrer d'où vient l'information.
CREATE TABLE IF NOT EXISTS company_contacts (
    id          bigserial PRIMARY KEY,
    company_id  bigint NOT NULL REFERENCES companies (id) ON DELETE CASCADE,
    kind        text NOT NULL CHECK (kind IN (
                    'offer_contact',      -- contact publié dans une offre
                    'careers_page',       -- page carrières
                    'recruitment_email',  -- adresse de recrutement publiée par l'entreprise
                    'phone',              -- standard publié
                    'registry_officer'    -- dirigeant, registre public des entreprises
                )),
    label       text NOT NULL DEFAULT '',
    value       text NOT NULL,
    source_url  text NOT NULL,
    found_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, kind, value)
);

-- Le suivi des candidatures : les données de l'étudiant, dans sa base, jamais publiées.
CREATE TABLE IF NOT EXISTS applications (
    id            bigserial PRIMARY KEY,
    offer_id      bigint REFERENCES offers (id) ON DELETE SET NULL,
    siret         text,                    -- candidature spontanée à un établissement
    company       text NOT NULL DEFAULT '',
    title         text NOT NULL DEFAULT '',  -- recopiés : ils restent si l'offre est retirée
    url           text NOT NULL DEFAULT '',
    status        text NOT NULL DEFAULT 'to_apply' CHECK (status IN (
                      'to_apply', 'sent', 'followed_up', 'interview', 'offer', 'rejected',
                      'dropped')),
    channel       text NOT NULL DEFAULT '',  -- contact publié, site carrières, e-mail, sur place
    contact       text NOT NULL DEFAULT '',
    applied_on    date,
    follow_up_on  date,                    -- prochaine relance prévue
    notes         text NOT NULL DEFAULT '',
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
-- Le jour où l'entreprise a répondu : entretien, proposition ou refus.
ALTER TABLE applications ADD COLUMN IF NOT EXISTS answered_on date;
