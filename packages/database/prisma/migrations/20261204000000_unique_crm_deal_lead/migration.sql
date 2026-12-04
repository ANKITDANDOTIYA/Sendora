-- Deduplicate any pre-existing duplicate CRM deals per lead before adding unique constraint.
-- Keep the earliest created deal for each lead and re-point any activities attached to duplicates.
WITH ranked_deals AS (
  SELECT
    "id",
    "lead",
    FIRST_VALUE("id") OVER (
      PARTITION BY "lead"
      ORDER BY "created" ASC, "id" ASC
    ) AS keep_id,
    ROW_NUMBER() OVER (
      PARTITION BY "lead"
      ORDER BY "created" ASC, "id" ASC
    ) AS rn
  FROM "crm_deals"
  WHERE "lead" IS NOT NULL
),
repointed AS (
  UPDATE "crm_activities" a
  SET "deal" = rd.keep_id
  FROM ranked_deals rd
  WHERE a."deal" = rd."id"
    AND rd.rn > 1
)
DELETE FROM "crm_deals" d
USING ranked_deals rd
WHERE d."id" = rd."id"
  AND rd.rn > 1;

-- Enforce at most one CrmDeal per CampaignEmail (lead)
CREATE UNIQUE INDEX "crm_deals_lead_key" ON "crm_deals"("lead");
