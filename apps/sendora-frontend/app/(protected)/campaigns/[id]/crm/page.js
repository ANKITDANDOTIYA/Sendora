"use client";

import { useState, useCallback, useEffect } from "react";
import { useParams } from "next/navigation";
import { SettingsIcon, UserPlusIcon } from "mage-icons-react/bulk";
import { RefreshIcon } from "mage-icons-react/stroke";
import { Users } from "lucide-react";
import useSWR, { mutate as globalMutate } from "swr";
import useSWRMutation from "swr/mutation";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { toast } from "sonner";
import fetcher from "@/lib/fetcher";
import instance from "@/lib/axios";
import { post, patch } from "@/lib/apis";
import { revalidateCampaignLeads } from "@/lib/revalidate-leads";
import KanbanBoard from "@/components/campaigns/crm/kanban-board";
import StageManager from "@/components/campaigns/crm/stage-manager";
import DealDetailPanel from "@/components/campaigns/crm/deal-detail-panel";
import AddLeadDialog from "@/components/campaigns/add-lead-dialog";
import AddExistingLeadsDialog from "@/components/campaigns/crm/add-existing-leads-dialog";

const EMPTY_ARRAY = [];

export default function CampaignCRMPage() {
  const params = useParams();
  const campaignId = params.id;

  const [activeDeal, setActiveDeal] = useState(null);
  const [selectedDeal, setSelectedDeal] = useState(null);
  const [stageManagerOpen, setStageManagerOpen] = useState(false);
  const [addLeadDialogOpen, setAddLeadDialogOpen] = useState(false);
  const [addExistingLeadsOpen, setAddExistingLeadsOpen] = useState(false);
  const [dealToRemove, setDealToRemove] = useState(null);
  const [isRemovingDeal, setIsRemovingDeal] = useState(false);

  // Fetch stages
  const {
    data: stages = EMPTY_ARRAY,
    mutate: mutateStages,
    isLoading: stagesLoading,
  } = useSWR(
    campaignId ? `/api/crm/stages?campaign=${campaignId}` : null,
    fetcher,
  );

  // Fetch deals
  const {
    data: deals = EMPTY_ARRAY,
    mutate: mutateDeals,
    isLoading: dealsLoading,
  } = useSWR(
    campaignId ? `/api/crm/deals?campaign=${campaignId}` : null,
    fetcher,
  );

  // Fetch activities for selected deal
  const { data: activities = EMPTY_ARRAY, mutate: mutateActivities } = useSWR(
    selectedDeal ? `/api/crm/activities?deal=${selectedDeal.id}` : null,
    fetcher,
  );

  // Seed stages
  const { trigger: seedStages, isMutating: isSeeding } = useSWRMutation(
    "/api/crm/stages/seed",
    post,
    {
      onSuccess: () => {
        mutateStages();
        toast.success("Default stages created");
      },
      onError: () => {
        toast.error("Failed to create default stages");
      },
    },
  );

  // Create stage
  const { trigger: createStage } = useSWRMutation(
    "/api/crm/stages",
    (url, { arg }) =>
      post(url, {
        arg: { ...arg, campaign: campaignId },
      }),
    {
      onSuccess: () => mutateStages(),
      onError: () => toast.error("Failed to create stage"),
    },
  );

  // Update stage
  const handleUpdateStage = useCallback(
    async (stageId, data) => {
      try {
        await patch(`/api/crm/stages/${stageId}`, { arg: data });
        mutateStages();
      } catch {
        toast.error("Failed to update stage");
      }
    },
    [mutateStages],
  );

  // Delete stage
  const handleDeleteStage = useCallback(
    async (stageId) => {
      // Check if any deals are in this stage
      const dealsInStage = deals.filter((d) => d.stage === stageId);
      if (dealsInStage.length > 0) {
        toast.error("Cannot delete stage with deals. Move them first.");
        return;
      }
      try {
        const { default: instance } = await import("@/lib/axios");
        await instance.delete(`/api/crm/stages/${stageId}`);
        mutateStages();
        toast.success("Stage deleted");
      } catch {
        toast.error("Failed to delete stage");
      }
    },
    [deals, mutateStages],
  );

  // Move deal to new stage
  const moveDealToStage = useCallback(
    async (dealId, fromStageId, toStageId) => {
      try {
        // Optimistically update
        mutateDeals(
          (current) =>
            current?.map((d) =>
              d.id === dealId ? { ...d, stage: toStageId } : d,
            ),
          false,
        );

        // Update deal
        await patch(`/api/crm/deals/${dealId}`, {
          arg: { stage: toStageId },
        });

        // Log activity
        await post("/api/crm/activities", {
          arg: {
            deal: dealId,
            campaign: campaignId,
            type: "STAGE_CHANGE",
            from_stage: fromStageId,
            to_stage: toStageId,
            description: "",
          },
        });

        mutateDeals();
        if (selectedDeal?.id === dealId) {
          mutateActivities();
          setSelectedDeal((prev) =>
            prev ? { ...prev, stage: toStageId } : prev,
          );
        }
      } catch {
        mutateDeals(); // rollback
        toast.error("Failed to move deal");
      }
    },
    [campaignId, mutateDeals, mutateActivities, selectedDeal],
  );

  // Add activity
  const handleAddActivity = useCallback(
    async (activityData) => {
      try {
        await post("/api/crm/activities", { arg: activityData });
        mutateActivities();
        toast.success("Activity logged");
      } catch {
        toast.error("Failed to log activity");
      }
    },
    [mutateActivities],
  );

  // Drag handlers
  const handleDragStart = useCallback(
    (event) => {
      const { active } = event;
      const deal = deals.find((d) => d.id === active.id);
      setActiveDeal(deal || null);
    },
    [deals],
  );

  const handleDragOver = useCallback(() => { }, []);

  const handleDragEnd = useCallback(
    (event) => {
      const { active, over } = event;
      setActiveDeal(null);

      if (!over) return;

      const dealId = active.id;
      const deal = deals.find((d) => d.id === dealId);
      if (!deal) return;

      // Determine target stage
      let targetStageId;
      if (over.data?.current?.type === "column") {
        targetStageId = over.id;
      } else if (over.data?.current?.type === "card") {
        const overDeal = deals.find((d) => d.id === over.id);
        targetStageId = overDeal?.stage;
      } else {
        // Dropped on a column droppable
        targetStageId = over.id;
      }

      if (targetStageId && targetStageId !== deal.stage) {
        moveDealToStage(dealId, deal.stage, targetStageId);
      }
    },
    [deals, moveDealToStage],
  );

  // Handle deal click
  const handleDealClick = useCallback((deal) => {
    setSelectedDeal(deal);
  }, []);

  // Handle stage change from detail panel
  const handlePanelStageChange = useCallback(
    (dealId, fromStageId, toStageId) => {
      moveDealToStage(dealId, fromStageId, toStageId);
    },
    [moveDealToStage],
  );

  // Auto-seed stages if none exist
  const handleSeedStages = () => {
    seedStages({ campaign: campaignId });
  };

  // After a new lead is added via AddLeadDialog, create a CRM deal for only that lead
  const handleLeadAdded = useCallback(
    async ({ email }) => {
      if (stages.length === 0 || !email) return;
      try {
        await post("/api/crm/deals/create-for-lead", {
          arg: {
            campaign: campaignId,
            email,
            stageId: stages[0].id,
          },
        });
        mutateDeals();
      } catch (error) {
        if (error?.response?.status === 409) {
          toast.info(
            error.response?.data?.message ||
            "This lead already has a CRM deal in this campaign.",
          );
          mutateDeals();
        }
      }
    },
    [stages, campaignId, mutateDeals],
  );

  // After existing campaign leads are added to CRM, refresh deals and campaign caches
  const handleExistingLeadsAdded = useCallback(() => {
    mutateDeals();
    revalidateCampaignLeads(campaignId);
  }, [campaignId, mutateDeals]);

  const handleRequestRemoveDeal = useCallback((deal) => {
    setDealToRemove(deal);
  }, []);

  const handleConfirmRemoveDeal = useCallback(async () => {
    if (!dealToRemove || isRemovingDeal) return;

    const targetDeal = dealToRemove;
    const targetLead = targetDeal.expand?.lead;
    const leadLabel = targetLead?.name || targetLead?.email || "this lead";

    setIsRemovingDeal(true);
    try {
      await instance.delete(
        `/api/crm/deals/${targetDeal.id}?campaign=${campaignId}`,
      );

      mutateDeals(
        (current) =>
          Array.isArray(current)
            ? current.filter((d) => d.id !== targetDeal.id)
            : current,
        false,
      );
      if (selectedDeal?.id === targetDeal.id) {
        setSelectedDeal(null);
      }
      if (activeDeal?.id === targetDeal.id) {
        setActiveDeal(null);
      }
      globalMutate(`/api/crm/activities?deal=${targetDeal.id}`, EMPTY_ARRAY, false);
      mutateDeals();
      revalidateCampaignLeads(campaignId);

      toast.success(`Removed ${leadLabel} from CRM deals`);
      setDealToRemove(null);
    } catch (error) {
      if (error?.response?.status === 404) {
        if (selectedDeal?.id === targetDeal.id) {
          setSelectedDeal(null);
        }
        mutateDeals();
        revalidateCampaignLeads(campaignId);
        toast.info("This deal was already removed from CRM.");
        setDealToRemove(null);
      } else {
        toast.error(
          error?.response?.data?.message ||
            "Failed to remove lead from CRM deals",
        );
      }
    } finally {
      setIsRemovingDeal(false);
    }
  }, [dealToRemove, isRemovingDeal, campaignId, mutateDeals, selectedDeal, activeDeal]);

  const isLoading = stagesLoading || dealsLoading;

  // Empty state - no stages
  if (!isLoading && stages.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center py-20 space-y-4">
        <div className="border border-black bg-white p-8 shadow-[4px_4px_0px_0px_rgba(0,0,0,1)] text-center max-w-md">
          <h3 className="text-lg font-bold mb-2">Set Up Your CRM Pipeline</h3>
          <p className="text-sm text-gray-500 mb-4">
            Create default pipeline stages to start tracking your leads through
            the sales process.
          </p>
          <Button onClick={handleSeedStages} disabled={isSeeding}>
            {isSeeding ? "Creating..." : "Create Default Stages"}
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Toolbar */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="text-sm text-gray-500">
            {deals.length} deal{deals.length !== 1 ? "s" : ""} in pipeline
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setAddExistingLeadsOpen(true)}
          >
            <Users className="w-3.5 h-3.5 mr-1.5" />
            Add Existing Leads
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setAddLeadDialogOpen(true)}
          >
            <UserPlusIcon className="w-3.5 h-3.5 mr-1.5" />
            Add New Lead
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              mutateStages();
              mutateDeals();
            }}
          >
            <RefreshIcon className="w-3.5 h-3.5 mr-1.5" />
            Refresh
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setStageManagerOpen(true)}
          >
            <SettingsIcon className="w-3.5 h-3.5 mr-1.5" />
            Manage Stages
          </Button>
        </div>
      </div>

      {/* Kanban Board */}
      {isLoading ? (
        <div className="flex items-center justify-center h-[500px] border border-black bg-white shadow-[4px_4px_0px_0px_rgba(0,0,0,1)]">
          <div className="border border-black p-4 shadow-[2px_2px_0px_0px_rgba(0,0,0,1)]">
            <p className="text-lg font-medium">Loading pipeline...</p>
          </div>
        </div>
      ) : (
        <KanbanBoard
          stages={stages}
          deals={deals}
          activeDeal={activeDeal}
          onDragStart={handleDragStart}
          onDragOver={handleDragOver}
          onDragEnd={handleDragEnd}
          onDealClick={handleDealClick}
          onRemoveDeal={handleRequestRemoveDeal}
        />
      )}

      {/* Stage Manager Dialog */}
      <StageManager
        open={stageManagerOpen}
        setOpen={setStageManagerOpen}
        stages={stages}
        onAdd={createStage}
        onUpdate={handleUpdateStage}
        onDelete={handleDeleteStage}
      />

      {/* Add New Lead Dialog */}
      <AddLeadDialog
        open={addLeadDialogOpen}
        setOpen={setAddLeadDialogOpen}
        campaign={campaignId}
        onSuccess={handleLeadAdded}
      />

      {/* Add Existing Leads Dialog */}
      <AddExistingLeadsDialog
        open={addExistingLeadsOpen}
        setOpen={setAddExistingLeadsOpen}
        campaignId={campaignId}
        stages={stages}
        existingDeals={deals}
        onSuccess={handleExistingLeadsAdded}
      />

      {/* Deal Detail Panel */}
      <DealDetailPanel
        open={!!selectedDeal}
        onClose={() => setSelectedDeal(null)}
        deal={selectedDeal}
        stages={stages}
        activities={activities}
        onStageChange={handlePanelStageChange}
        onAddActivity={handleAddActivity}
        onRemoveDeal={handleRequestRemoveDeal}
      />

      {/* Confirm Remove Deal Dialog */}
      <Dialog
        open={!!dealToRemove}
        onOpenChange={(open) => {
          if (!open && !isRemovingDeal) setDealToRemove(null);
        }}
      >
        <DialogContent className="sm:max-w-[440px] bg-white">
          <DialogHeader>
            <DialogTitle>Remove Lead from CRM Deals</DialogTitle>
            <DialogDescription>
              Are you sure you want to remove{" "}
              <strong className="text-black">
                {dealToRemove?.expand?.lead?.name ||
                  dealToRemove?.expand?.lead?.email ||
                  "this lead"}
              </strong>
              {dealToRemove?.expand?.lead?.name &&
              dealToRemove?.expand?.lead?.email
                ? ` (${dealToRemove.expand.lead.email})`
                : ""}{" "}
              from the CRM pipeline?
            </DialogDescription>
          </DialogHeader>
          <p className="text-xs text-gray-600">
            This removes the CRM deal and its CRM activity timeline. The lead
            will remain in this campaign and can be re-added later via{" "}
            <strong>Add Existing Leads</strong>.
          </p>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setDealToRemove(null)}
              disabled={isRemovingDeal}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={handleConfirmRemoveDeal}
              disabled={isRemovingDeal}
            >
              {isRemovingDeal ? "Removing..." : "Remove Deal"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
