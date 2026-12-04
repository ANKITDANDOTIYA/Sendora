import { NextResponse } from "next/server";
import prisma from "@/lib/prisma";
import { shapeCrmDeal, isUniqueConstraintError } from "@/lib/crm-deals";

export async function POST(request) {
  const { campaign, leadId, email, stageId } = await request.json();

  if (!campaign || !stageId || (!leadId && !email)) {
    return NextResponse.json(
      { message: "campaign, stageId, and either leadId or email are required" },
      { status: 400 },
    );
  }

  try {
    const outcome = await prisma.$transaction(async (tx) => {
      const stage = await tx.crmStage.findFirst({
        where: { id: stageId, campaignId: campaign },
      });

      if (!stage) {
        return { errorStatus: 404, message: "CRM stage not found in this campaign" };
      }

      const lead = leadId
        ? await tx.campaignEmail.findFirst({
            where: { id: leadId, campaignId: campaign },
          })
        : await tx.campaignEmail.findFirst({
            where: {
              campaignId: campaign,
              email: { equals: email.trim(), mode: "insensitive" },
            },
            orderBy: { created: "desc" },
          });

      if (!lead) {
        return { errorStatus: 404, message: "Lead not found in this campaign" };
      }

      const existingDeal = await tx.crmDeal.findFirst({
        where: { leadId: lead.id },
        include: { lead: true, stage: true },
      });

      if (existingDeal) {
        return {
          conflict: true,
          lead,
          deal: existingDeal,
        };
      }

      const deal = await tx.crmDeal.create({
        data: {
          leadId: lead.id,
          campaignId: campaign,
          stageId: stage.id,
        },
        include: { lead: true, stage: true },
      });

      return { deal };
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
          message: `Lead (${outcome.lead.email || outcome.lead.id}) already has a CRM deal in this campaign.`,
          alreadyExists: true,
          deal: shapeCrmDeal(outcome.deal),
        },
        { status: 409 },
      );
    }

    return NextResponse.json(shapeCrmDeal(outcome.deal));
  } catch (error) {
    if (isUniqueConstraintError(error)) {
      return NextResponse.json(
        {
          message: `Lead (${email || leadId}) already has a CRM deal in this campaign.`,
          alreadyExists: true,
        },
        { status: 409 },
      );
    }
    console.error("[API] Error creating deal for lead:", error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}
