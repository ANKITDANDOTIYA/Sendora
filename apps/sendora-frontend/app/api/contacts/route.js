import { NextResponse } from "next/server";
import prisma from "@/lib/prisma";

export async function GET(request) {
  const searchParams = new URL(request.url).searchParams;
  const campaign = searchParams.get("campaign");
  const includeCrmDeals = searchParams.get("includeCrmDeals") === "true";
  const excludeCrmDeals = searchParams.get("excludeCrmDeals") === "true";

  if (!campaign) {
    return NextResponse.json(
      { message: "campaign is required" },
      { status: 400 },
    );
  }

  try {
    const where = { campaignId: campaign };
    if (excludeCrmDeals) {
      where.crmDeals = { none: {} };
    }

    const queryOptions = { where };
    if (includeCrmDeals) {
      queryOptions.include = {
        crmDeals: { select: { id: true, stageId: true } },
      };
    }
    if (includeCrmDeals || excludeCrmDeals) {
      queryOptions.orderBy = { created: "desc" };
    }

    const records = await prisma.campaignEmail.findMany(queryOptions);

    if (includeCrmDeals) {
      const shaped = records.map(({ crmDeals = [], ...rest }) => ({
        ...rest,
        hasCrmDeal: crmDeals.length > 0,
        crmDealId: crmDeals[0]?.id || null,
        crmDeals,
      }));
      return NextResponse.json(shaped);
    }

    return NextResponse.json(records);
  } catch (error) {
    console.error(
      `[API] Error getting all contacts for campaign ${campaign}:`,
      error,
    );
    return NextResponse.json(
      { message: "Something went wrong" },
      { status: 500 },
    );
  }
}
