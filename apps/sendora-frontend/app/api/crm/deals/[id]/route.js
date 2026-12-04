import { NextResponse } from "next/server";
import prisma from "@/lib/prisma";
import { shapeCrmDeal } from "@/lib/crm-deals";

export async function PATCH(request, { params }) {
  const dealId = params.id;
  const body = await request.json();

  try {
    const data = {};
    if (body.lead !== undefined) data.leadId = body.lead;
    if (body.campaign !== undefined) data.campaignId = body.campaign;
    if (body.stage !== undefined) data.stageId = body.stage;

    const record = await prisma.crmDeal.update({
      where: { id: dealId },
      data,
      include: { lead: true, stage: true },
    });

    return NextResponse.json(shapeCrmDeal(record));
  } catch (error) {
    if (error?.code === "P2025") {
      return NextResponse.json(
        { message: "CRM deal not found" },
        { status: 404 },
      );
    }
    console.error(`[API] Error updating CRM deal ${dealId}:`, error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}

export async function DELETE(request, { params }) {
  const dealId = params?.id;
  const campaign = request?.url
    ? new URL(request.url).searchParams.get("campaign")
    : null;

  if (!dealId) {
    return NextResponse.json(
      { message: "Deal ID is required" },
      { status: 400 },
    );
  }

  try {
    const outcome = await prisma.$transaction(async (tx) => {
      const existing = await tx.crmDeal.findUnique({
        where: { id: dealId },
        select: { id: true, leadId: true, campaignId: true },
      });

      if (!existing || (campaign && existing.campaignId !== campaign)) {
        return { notFound: true };
      }

      // Remove activities tied to this deal so no orphaned records remain on the campaign
      await tx.crmActivity.deleteMany({
        where: { dealId: existing.id },
      });

      // Delete only the CrmDeal; keep the CampaignEmail lead intact in the campaign
      await tx.crmDeal.delete({
        where: { id: existing.id },
      });

      return { deleted: existing };
    });

    if (outcome.notFound) {
      return NextResponse.json(
        { message: "CRM deal not found in this campaign" },
        { status: 404 },
      );
    }

    return NextResponse.json({
      success: true,
      deletedDealId: outcome.deleted.id,
      leadId: outcome.deleted.leadId,
      campaignId: outcome.deleted.campaignId,
    });
  } catch (error) {
    if (error?.code === "P2025") {
      return NextResponse.json(
        { message: "CRM deal not found" },
        { status: 404 },
      );
    }
    console.error(`[API] Error deleting CRM deal ${dealId}:`, error);
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}
