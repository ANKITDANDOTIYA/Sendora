/**
 * Shared helpers for CRM deals and campaign lead selection.
 */

/**
 * Reshape a Prisma CrmDeal record into the frontend's expected format.
 * Preserves existing `expand` shape while exposing `stage` as `stageId`.
 */
export function shapeCrmDeal(record) {
  if (!record) return null;
  const { lead, stage, ...rest } = record;
  return {
    ...rest,
    stage: rest.stageId,
    expand: { lead, stage },
  };
}

/**
 * Detect Prisma unique constraint violation (P2002) or Postgres 23505.
 */
export function isUniqueConstraintError(error) {
  return (
    error?.code === "P2002" ||
    error?.cause?.code === "23505" ||
    error?.meta?.driverAdapterError?.cause?.originalCode === "23505"
  );
}

/**
 * Exclude CampaignEmail records that already have an associated CrmDeal.
 * Checks both server-provided deal metadata on the lead and the client's deals list.
 *
 * @param {Array} campaignLeads - CampaignEmail records belonging to the campaign
 * @param {Array} existingDeals - Current CrmDeal records for the campaign
 * @returns {Array} CampaignEmail records without an associated CrmDeal
 */
export function filterAvailableCampaignLeads(
  campaignLeads = [],
  existingDeals = [],
) {
  if (!Array.isArray(campaignLeads)) return [];

  const dealLeadIds = new Set(
    (Array.isArray(existingDeals) ? existingDeals : [])
      .map((d) => d?.leadId || d?.lead || d?.expand?.lead?.id)
      .filter(Boolean),
  );

  return campaignLeads.filter((lead) => {
    if (!lead?.id) return false;
    if (lead.hasCrmDeal === true) return false;
    if (Array.isArray(lead.crmDeals) && lead.crmDeals.length > 0) return false;
    if (dealLeadIds.has(lead.id)) return false;
    return true;
  });
}
