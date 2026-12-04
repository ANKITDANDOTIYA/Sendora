/**
 * Tests for CRM lead deduplication, Add New Lead flow, and Add Existing Leads flow.
 *
 * Verifies:
 *  - GET /api/contacts with includeCrmDeals & excludeCrmDeals
 *  - filterAvailableCampaignLeads helper excludes leads with existing CrmDeals
 *  - POST /api/contacts/import new lead vs duplicate campaign lead (409)
 *  - POST /api/crm/deals/create-for-lead (new & existing lead by leadId/email, 409 duplicate, P2002 race)
 *  - POST /api/crm/deals/bulk-create (selected leadIds, initial stageId, skip & 409 all-duplicates)
 *  - POST /api/crm/deals (transaction duplicate check & P2002)
 */

"use strict";

jest.mock("@sendora/database/client", () => ({ PrismaClient: jest.fn() }), {
  virtual: true,
});

const mockTx = {
  campaignEmail: {
    findFirst: jest.fn(),
    findMany: jest.fn(),
  },
  crmStage: {
    findFirst: jest.fn(),
  },
  crmDeal: {
    findFirst: jest.fn(),
    findUnique: jest.fn(),
    findMany: jest.fn(),
    create: jest.fn(),
    createMany: jest.fn(),
    delete: jest.fn(),
  },
  crmActivity: {
    deleteMany: jest.fn(),
  },
};

const mockPrisma = {
  campaignEmail: {
    findMany: jest.fn(),
    createMany: jest.fn(),
  },
  campaign: {
    findUnique: jest.fn(),
  },
  user: {
    update: jest.fn(),
  },
  crmDeal: {
    findMany: jest.fn(),
  },
  $transaction: jest.fn(async (cb) => cb(mockTx)),
};

jest.mock("@/lib/prisma", () => ({
  __esModule: true,
  default: mockPrisma,
}));

const { GET: getContacts } = require("@/app/api/contacts/route.js");
const { POST: importContacts } = require("@/app/api/contacts/import/route.js");
const {
  GET: getCrmDeals,
  POST: createCrmDeal,
} = require("@/app/api/crm/deals/route.js");
const {
  POST: createDealForLead,
} = require("@/app/api/crm/deals/create-for-lead/route.js");
const {
  POST: bulkCreateDeals,
} = require("@/app/api/crm/deals/bulk-create/route.js");
const {
  DELETE: deleteCrmDeal,
} = require("@/app/api/crm/deals/[id]/route.js");
const {
  filterAvailableCampaignLeads,
  shapeCrmDeal,
} = require("@/lib/crm-deals.js");

function makePostRequest(body) {
  return {
    json: async () => body,
    headers: { get: () => null },
  };
}

function makeGetRequest(url) {
  return { url };
}

async function unwrap(promise) {
  const res = await promise;
  const body = await res.json();
  return { status: res.status, body };
}

beforeEach(() => {
  jest.clearAllMocks();
  mockPrisma.$transaction.mockImplementation(async (cb) => cb(mockTx));
});

describe("filterAvailableCampaignLeads", () => {
  test("excludes leads that already have a CrmDeal via server metadata or existing deals list", () => {
    const campaignLeads = [
      { id: "lead-1", name: "Alice", email: "alice@test.com", hasCrmDeal: true },
      { id: "lead-2", name: "Bob", email: "bob@test.com", crmDeals: [{ id: "deal-2" }] },
      { id: "lead-3", name: "Carol", email: "carol@test.com", hasCrmDeal: false, crmDeals: [] },
      { id: "lead-4", name: "Dave", email: "dave@test.com", hasCrmDeal: false, crmDeals: [] },
    ];
    const existingDeals = [{ id: "deal-3", leadId: "lead-3", stage: "stage-1" }];

    const available = filterAvailableCampaignLeads(campaignLeads, existingDeals);
    expect(available.map((l) => l.id)).toEqual(["lead-4"]);
  });
});

describe("GET /api/contacts", () => {
  test("returns 400 when campaign is missing", async () => {
    const { status, body } = await unwrap(
      getContacts(makeGetRequest("http://localhost/api/contacts")),
    );
    expect(status).toBe(400);
    expect(body.message).toMatch(/campaign is required/i);
  });

  test("includes hasCrmDeal status when includeCrmDeals=true", async () => {
    mockPrisma.campaignEmail.findMany.mockResolvedValue([
      {
        id: "lead-1",
        name: "Alice",
        email: "alice@test.com",
        crmDeals: [{ id: "deal-1", stageId: "stage-1" }],
      },
      {
        id: "lead-2",
        name: "Bob",
        email: "bob@test.com",
        crmDeals: [],
      },
    ]);

    const { status, body } = await unwrap(
      getContacts(
        makeGetRequest("http://localhost/api/contacts?campaign=camp-1&includeCrmDeals=true"),
      ),
    );

    expect(status).toBe(200);
    expect(body[0].hasCrmDeal).toBe(true);
    expect(body[0].crmDealId).toBe("deal-1");
    expect(body[1].hasCrmDeal).toBe(false);
    expect(body[1].crmDealId).toBeNull();
  });

  test("filters out leads with existing CrmDeal when excludeCrmDeals=true", async () => {
    mockPrisma.campaignEmail.findMany.mockResolvedValue([
      { id: "lead-2", name: "Bob", email: "bob@test.com" },
    ]);

    const { status, body } = await unwrap(
      getContacts(
        makeGetRequest("http://localhost/api/contacts?campaign=camp-1&excludeCrmDeals=true"),
      ),
    );

    expect(status).toBe(200);
    expect(mockPrisma.campaignEmail.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: { campaignId: "camp-1", crmDeals: { none: {} } },
      }),
    );
    expect(body).toHaveLength(1);
  });
});

describe("New Lead flow (/api/contacts/import + /api/crm/deals/create-for-lead)", () => {
  test("imports a brand new lead and creates a CrmDeal without modifying CampaignEmail status", async () => {
    mockPrisma.campaignEmail.findMany.mockResolvedValue([]);
    mockPrisma.campaignEmail.createMany.mockResolvedValue({ count: 1 });
    mockPrisma.campaign.findUnique.mockResolvedValue({
      id: "camp-1",
      status: "PAUSED",
      user: { id: "user-1", timezone: "UTC" },
    });

    const importRes = await unwrap(
      importContacts(
        makePostRequest({
          campaign: "camp-1",
          contacts: [{ name: "New Lead", email: "newlead@test.com" }],
        }),
      ),
    );
    expect(importRes.status).toBe(200);
    expect(importRes.body.count).toBe(1);

    mockTx.crmStage.findFirst.mockResolvedValue({ id: "stage-1", campaignId: "camp-1", name: "Email Added" });
    mockTx.campaignEmail.findFirst.mockResolvedValue({
      id: "lead-new",
      name: "New Lead",
      email: "newlead@test.com",
      status: "PENDING",
      campaignId: "camp-1",
    });
    mockTx.crmDeal.findFirst.mockResolvedValue(null);
    mockTx.crmDeal.create.mockResolvedValue({
      id: "deal-new",
      leadId: "lead-new",
      campaignId: "camp-1",
      stageId: "stage-1",
      lead: { id: "lead-new", name: "New Lead", email: "newlead@test.com", status: "PENDING" },
      stage: { id: "stage-1", name: "Email Added" },
    });

    const dealRes = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-1",
          email: "newlead@test.com",
          stageId: "stage-1",
        }),
      ),
    );

    expect(dealRes.status).toBe(200);
    expect(dealRes.body.id).toBe("deal-new");
    expect(dealRes.body.leadId).toBe("lead-new");
    expect(dealRes.body.stage).toBe("stage-1");
    expect(dealRes.body.expand.lead.status).toBe("PENDING");
  });

  test("rejects importing a lead that already exists in CampaignEmail with 409", async () => {
    mockPrisma.campaignEmail.findMany.mockResolvedValue([
      { email: "existing@test.com" },
    ]);

    const { status, body } = await unwrap(
      importContacts(
        makePostRequest({
          campaign: "camp-1",
          contacts: [{ name: "Existing", email: "existing@test.com" }],
        }),
      ),
    );

    expect(status).toBe(409);
    expect(body.message).toMatch(/already exists/i);
  });
});

describe("Existing Lead flow (/api/crm/deals/create-for-lead & /api/crm/deals/bulk-create)", () => {
  test("creates a CrmDeal for an existing CampaignEmail selected by leadId and assigns selected stage", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({
      id: "stage-2",
      campaignId: "camp-1",
      name: "Meeting",
    });
    mockTx.campaignEmail.findFirst.mockResolvedValue({
      id: "lead-existing",
      name: "Existing Lead",
      email: "existing@test.com",
      status: "RUNNING",
      campaignId: "camp-1",
    });
    mockTx.crmDeal.findFirst.mockResolvedValue(null);
    mockTx.crmDeal.create.mockResolvedValue({
      id: "deal-101",
      leadId: "lead-existing",
      campaignId: "camp-1",
      stageId: "stage-2",
      lead: { id: "lead-existing", name: "Existing Lead", email: "existing@test.com", status: "RUNNING" },
      stage: { id: "stage-2", name: "Meeting" },
    });

    const { status, body } = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-1",
          leadId: "lead-existing",
          email: "existing@test.com",
          stageId: "stage-2",
        }),
      ),
    );

    expect(status).toBe(200);
    expect(mockTx.campaignEmail.findFirst).toHaveBeenCalledWith({
      where: { id: "lead-existing", campaignId: "camp-1" },
    });
    expect(mockPrisma.campaignEmail.createMany).not.toHaveBeenCalled();
    expect(body.stage).toBe("stage-2");
    expect(body.leadId).toBe("lead-existing");
    expect(body.expand.lead.status).toBe("RUNNING");
  });

  test("returns 409 with meaningful message if lead already has a CRM deal", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({ id: "stage-2", campaignId: "camp-1" });
    mockTx.campaignEmail.findFirst.mockResolvedValue({
      id: "lead-1",
      email: "dup@test.com",
      campaignId: "camp-1",
    });
    mockTx.crmDeal.findFirst.mockResolvedValue({
      id: "deal-existing",
      leadId: "lead-1",
      campaignId: "camp-1",
      stageId: "stage-1",
      lead: { id: "lead-1", email: "dup@test.com" },
      stage: { id: "stage-1", name: "Email Added" },
    });

    const { status, body } = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-1",
          leadId: "lead-1",
          stageId: "stage-2",
        }),
      ),
    );

    expect(status).toBe(409);
    expect(body.alreadyExists).toBe(true);
    expect(body.message).toMatch(/already has a CRM deal/i);
    expect(mockTx.crmDeal.create).not.toHaveBeenCalled();
  });

  test("catches Prisma P2002 race condition and returns 409", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({ id: "stage-1", campaignId: "camp-1" });
    mockTx.campaignEmail.findFirst.mockResolvedValue({
      id: "lead-1",
      email: "race@test.com",
      campaignId: "camp-1",
    });
    mockTx.crmDeal.findFirst.mockResolvedValue(null);
    mockTx.crmDeal.create.mockRejectedValue({ code: "P2002" });

    const { status, body } = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-1",
          leadId: "lead-1",
          stageId: "stage-1",
        }),
      ),
    );

    expect(status).toBe(409);
    expect(body.alreadyExists).toBe(true);
    expect(body.message).toMatch(/already has a CRM deal/i);
  });

  test("bulk-create creates deals only for selected leadIds without deals and assigns selected stage", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({
      id: "stage-3",
      campaignId: "camp-1",
      name: "Reply Received",
    });
    mockTx.campaignEmail.findMany.mockResolvedValue([
      { id: "lead-1", campaignId: "camp-1", email: "one@test.com" },
      { id: "lead-2", campaignId: "camp-1", email: "two@test.com" },
      { id: "lead-3", campaignId: "camp-1", email: "three@test.com" },
    ]);
    mockTx.crmDeal.findMany
      .mockResolvedValueOnce([{ leadId: "lead-2" }]) // existing check
      .mockResolvedValueOnce([
        {
          id: "deal-1",
          leadId: "lead-1",
          campaignId: "camp-1",
          stageId: "stage-3",
          lead: { id: "lead-1", email: "one@test.com" },
          stage: { id: "stage-3", name: "Reply Received" },
        },
        {
          id: "deal-3",
          leadId: "lead-3",
          campaignId: "camp-1",
          stageId: "stage-3",
          lead: { id: "lead-3", email: "three@test.com" },
          stage: { id: "stage-3", name: "Reply Received" },
        },
      ]);
    mockTx.crmDeal.createMany.mockResolvedValue({ count: 2 });

    const { status, body } = await unwrap(
      bulkCreateDeals(
        makePostRequest({
          campaign: "camp-1",
          leadIds: ["lead-1", "lead-2", "lead-3"],
          stageId: "stage-3",
        }),
      ),
    );

    expect(status).toBe(200);
    expect(body.created).toBe(2);
    expect(body.skipped).toBe(1);
    expect(mockTx.crmDeal.createMany).toHaveBeenCalledWith({
      data: [
        { leadId: "lead-1", campaignId: "camp-1", stageId: "stage-3" },
        { leadId: "lead-3", campaignId: "camp-1", stageId: "stage-3" },
      ],
    });
  });

  test("bulk-create returns 409 when all selected leads already have CRM deals", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({ id: "stage-1", campaignId: "camp-1" });
    mockTx.campaignEmail.findMany.mockResolvedValue([
      { id: "lead-1", campaignId: "camp-1", email: "one@test.com" },
      { id: "lead-2", campaignId: "camp-1", email: "two@test.com" },
    ]);
    mockTx.crmDeal.findMany.mockResolvedValue([
      { leadId: "lead-1" },
      { leadId: "lead-2" },
    ]);

    const { status, body } = await unwrap(
      bulkCreateDeals(
        makePostRequest({
          campaign: "camp-1",
          leadIds: ["lead-1", "lead-2"],
          stageId: "stage-1",
        }),
      ),
    );

    expect(status).toBe(409);
    expect(body.alreadyExists).toBe(true);
    expect(body.message).toMatch(/already have CRM deals/i);
    expect(mockTx.crmDeal.createMany).not.toHaveBeenCalled();
  });

  test("POST /api/crm/deals prevents duplicate CrmDeal creation with 409", async () => {
    mockTx.campaignEmail.findFirst.mockResolvedValue({
      id: "lead-1",
      email: "dup@test.com",
      campaignId: "camp-1",
    });
    mockTx.crmStage.findFirst.mockResolvedValue({
      id: "stage-1",
      campaignId: "camp-1",
    });
    mockTx.crmDeal.findFirst.mockResolvedValue({
      id: "deal-1",
      leadId: "lead-1",
      campaignId: "camp-1",
      stageId: "stage-1",
      lead: { id: "lead-1", email: "dup@test.com" },
      stage: { id: "stage-1", name: "Email Added" },
    });

    const { status, body } = await unwrap(
      createCrmDeal(
        makePostRequest({
          lead: "lead-1",
          campaign: "camp-1",
          stage: "stage-1",
        }),
      ),
    );

    expect(status).toBe(409);
    expect(body.alreadyExists).toBe(true);
    expect(mockTx.crmDeal.create).not.toHaveBeenCalled();
  });

  test("rejects invalid stageId that does not belong to the selected campaign with 404", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue(null);

    const singleRes = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-1",
          leadId: "lead-1",
          stageId: "stage-from-other-campaign",
        }),
      ),
    );
    expect(singleRes.status).toBe(404);
    expect(singleRes.body.message).toMatch(/stage not found/i);

    const bulkRes = await unwrap(
      bulkCreateDeals(
        makePostRequest({
          campaign: "camp-1",
          leadIds: ["lead-1", "lead-2"],
          stageId: "stage-from-other-campaign",
        }),
      ),
    );
    expect(bulkRes.status).toBe(404);
    expect(bulkRes.body.message).toMatch(/stage not found/i);
    expect(mockTx.crmDeal.createMany).not.toHaveBeenCalled();
  });

  test("rejects leadId belonging to a different campaign with 404", async () => {
    mockTx.crmStage.findFirst.mockResolvedValue({ id: "stage-1", campaignId: "camp-2" });
    mockTx.campaignEmail.findFirst.mockResolvedValue(null);

    const { status, body } = await unwrap(
      createDealForLead(
        makePostRequest({
          campaign: "camp-2",
          leadId: "lead-from-camp-1",
          stageId: "stage-1",
        }),
      ),
    );
    expect(status).toBe(404);
    expect(body.message).toMatch(/lead not found/i);
    expect(mockTx.crmDeal.create).not.toHaveBeenCalled();
  });
});

describe("shapeCrmDeal", () => {
  test("reshapes deal consistently with stage and expand fields", () => {
    const shaped = shapeCrmDeal({
      id: "deal-1",
      leadId: "lead-1",
      campaignId: "camp-1",
      stageId: "stage-1",
      lead: { id: "lead-1", name: "Alice" },
      stage: { id: "stage-1", name: "Email Added" },
    });
    expect(shaped.stage).toBe("stage-1");
    expect(shaped.expand.lead.name).toBe("Alice");
    expect(shaped.expand.stage.name).toBe("Email Added");
  });
});

describe("DELETE /api/crm/deals/[id]", () => {
  test("deletes deal activities and CrmDeal inside transaction while preserving CampaignEmail", async () => {
    mockTx.crmDeal.findUnique.mockResolvedValue({
      id: "deal-1",
      leadId: "lead-1",
      campaignId: "camp-1",
    });
    mockTx.crmActivity.deleteMany.mockResolvedValue({ count: 2 });
    mockTx.crmDeal.delete.mockResolvedValue({ id: "deal-1" });

    const { status, body } = await unwrap(
      deleteCrmDeal(
        makeGetRequest("http://localhost/api/crm/deals/deal-1?campaign=camp-1"),
        { params: { id: "deal-1" } },
      ),
    );

    expect(status).toBe(200);
    expect(body.success).toBe(true);
    expect(body.deletedDealId).toBe("deal-1");
    expect(body.leadId).toBe("lead-1");
    expect(mockTx.crmActivity.deleteMany).toHaveBeenCalledWith({
      where: { dealId: "deal-1" },
    });
    expect(mockTx.crmDeal.delete).toHaveBeenCalledWith({
      where: { id: "deal-1" },
    });
  });

  test("returns 404 when deal does not exist or belongs to a different campaign", async () => {
    mockTx.crmDeal.findUnique.mockResolvedValue({
      id: "deal-1",
      leadId: "lead-1",
      campaignId: "camp-other",
    });

    const { status, body } = await unwrap(
      deleteCrmDeal(
        makeGetRequest("http://localhost/api/crm/deals/deal-1?campaign=camp-1"),
        { params: { id: "deal-1" } },
      ),
    );

    expect(status).toBe(404);
    expect(body.message).toMatch(/not found/i);
    expect(mockTx.crmActivity.deleteMany).not.toHaveBeenCalled();
    expect(mockTx.crmDeal.delete).not.toHaveBeenCalled();
  });

  test("removed lead becomes eligible again in filterAvailableCampaignLeads", () => {
    const campaignLeads = [
      { id: "lead-1", name: "Alice", email: "alice@test.com", crmDeals: [] },
      { id: "lead-2", name: "Bob", email: "bob@test.com", crmDeals: [{ id: "deal-2" }] },
    ];
    const remainingDeals = [{ id: "deal-2", leadId: "lead-2", stage: "stage-1" }];

    const eligible = filterAvailableCampaignLeads(campaignLeads, remainingDeals);
    expect(eligible.map((l) => l.id)).toEqual(["lead-1"]);
  });
});
