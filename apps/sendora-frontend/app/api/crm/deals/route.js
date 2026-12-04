import { NextResponse } from "next/server";
import prisma from "@/lib/prisma";
import { shapeCrmDeal, isUniqueConstraintError } from "@/lib/crm-deals";

export async function GET(request) {
  const searchParams = new URL(request.url).searchParams;
  const campaign = searchParams.get("campaign");
  const stage = searchParams.get("stage");

  if (!campaign) {
    return NextResponse.json(
      { message: "campaign is required" },
      { status: 400 },
    );
  }

  try {
    const where = { campaignId: campaign };
    if (stage) where.stageId = stage;

    const records = await prisma.crmDeal.findMany({
      where,
      orderBy: { created: "desc" },
      include: { lead: true, stage: true },
    });

    return NextResponse.json(records.map(shapeCrmDeal));
  } catch (error) {
    console.error("[API] Error getting CRM deals:", error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}

export async function POST(request) {
  const body = await request.json();
  const leadId = body.leadId || body.lead;
  const campaignId = body.campaignId || body.campaign;
  const stageId = body.stageId || body.stage;

  if (!leadId || !campaignId || !stageId) {
    return NextResponse.json(
      { message: "lead, campaign, and stage are required" },
      { status: 400 },
    );
  }

  try {
    const outcome = await prisma.$transaction(async (tx) => {
      const [lead, stage] = await Promise.all([
        tx.campaignEmail.findFirst({
          where: { id: leadId, campaignId },
        }),
        tx.crmStage.findFirst({
          where: { id: stageId, campaignId },
        }),
      ]);

      if (!lead) {
        return { errorStatus: 404, message: "Lead not found in this campaign" };
      }

      if (!stage) {
        return { errorStatus: 404, message: "CRM stage not found in this campaign" };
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

      const createdDeal = await tx.crmDeal.create({
        data: {
          leadId: lead.id,
          campaignId,
          stageId: stage.id,
        },
        include: { lead: true, stage: true },
      });

      return { deal: createdDeal };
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
          message: "This lead already has a CRM deal in this campaign.",
          alreadyExists: true,
        },
        { status: 409 },
      );
    }
    console.error("[API] Error creating CRM deal:", error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}
