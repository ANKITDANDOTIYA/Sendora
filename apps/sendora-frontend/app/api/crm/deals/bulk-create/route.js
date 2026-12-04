import { NextResponse } from "next/server";
import prisma from "@/lib/prisma";
import { shapeCrmDeal, isUniqueConstraintError } from "@/lib/crm-deals";

export async function POST(request) {
  const { campaign, defaultStageId, stageId, leadIds } = await request.json();
  const targetStageId = stageId || defaultStageId;

  if (!campaign || !targetStageId) {
    return NextResponse.json(
      { message: "campaign and stageId (or defaultStageId) are required" },
      { status: 400 },
    );
  }

  let uniqueLeadIds = null;
  if (leadIds !== undefined) {
    if (!Array.isArray(leadIds)) {
      return NextResponse.json(
        { message: "leadIds must be an array" },
        { status: 400 },
      );
    }
    uniqueLeadIds = [...new Set(leadIds.filter((id) => typeof id === "string" && id.trim() !== ""))];
    if (uniqueLeadIds.length === 0) {
      return NextResponse.json(
        { message: "Please select at least one lead" },
        { status: 400 },
      );
    }
  }

  try {
    const outcome = await prisma.$transaction(async (tx) => {
      const stage = await tx.crmStage.findFirst({
        where: { id: targetStageId, campaignId: campaign },
      });

      if (!stage) {
        return { errorStatus: 404, message: "CRM stage not found in this campaign" };
      }

      const leads = await tx.campaignEmail.findMany({
        where: {
          campaignId: campaign,
          ...(uniqueLeadIds ? { id: { in: uniqueLeadIds } } : {}),
        },
      });

      if (uniqueLeadIds && leads.length === 0) {
        return { errorStatus: 404, message: "Selected leads were not found in this campaign" };
      }

      const leadIdList = leads.map((l) => l.id);
      const existingDeals =
        leadIdList.length > 0
          ? await tx.crmDeal.findMany({
              where: { leadId: { in: leadIdList } },
              select: { leadId: true },
            })
          : [];

      const existingLeadIds = new Set(existingDeals.map((d) => d.leadId));
      const leadsToCreate = leads.filter((l) => !existingLeadIds.has(l.id));
      const skipped = leads.length - leadsToCreate.length;

      if (uniqueLeadIds && leadsToCreate.length === 0) {
        return {
          conflict: true,
          skipped,
          total: leads.length,
        };
      }

      let createdDeals = [];
      if (leadsToCreate.length > 0) {
        const createdLeadIds = leadsToCreate.map((l) => l.id);
        await tx.crmDeal.createMany({
          data: createdLeadIds.map((id) => ({
            leadId: id,
            campaignId: campaign,
            stageId: stage.id,
          })),
        });

        createdDeals = await tx.crmDeal.findMany({
          where: {
            campaignId: campaign,
            leadId: { in: createdLeadIds },
          },
          include: { lead: true, stage: true },
        });
      }

      return {
        created: createdDeals.length,
        skipped,
        total: leads.length,
        deals: createdDeals.map(shapeCrmDeal),
      };
    });

    if (outcome.errorStatus) {
      return NextResponse.json(
        { message: outcome.message },
        { status: outcome.errorStatus },
      );
    }

    if (outcome.conflict) {
      return NextResponse.json(
        {
          message:
            outcome.total === 1
              ? "Selected lead already has a CRM deal in this campaign."
              : "All selected leads already have CRM deals in this campaign.",
          alreadyExists: true,
          created: 0,
          skipped: outcome.skipped,
          total: outcome.total,
          deals: [],
        },
        { status: 409 },
      );
    }

    return NextResponse.json({
      created: outcome.created,
      skipped: outcome.skipped,
      total: outcome.total,
      deals: outcome.deals,
    });
  } catch (error) {
    if (isUniqueConstraintError(error)) {
      return NextResponse.json(
        {
          message: "One or more selected leads already have a CRM deal in this campaign.",
          alreadyExists: true,
        },
        { status: 409 },
      );
    }
    console.error("[API] Error bulk creating CRM deals:", error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}
