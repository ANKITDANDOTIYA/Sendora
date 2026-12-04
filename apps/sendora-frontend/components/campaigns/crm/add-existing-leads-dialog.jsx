"use client";

import { useState, useMemo, useEffect } from "react";
import useSWR from "swr";
import { toast } from "sonner";
import { Search, AlertCircle, Users } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Checkbox } from "@/components/ui/checkbox";
import fetcher from "@/lib/fetcher";
import { post } from "@/lib/apis";
import { filterAvailableCampaignLeads } from "@/lib/crm-deals";

const EMPTY_ARRAY = [];

export default function AddExistingLeadsDialog({
  open = false,
  setOpen,
  campaignId,
  stages = EMPTY_ARRAY,
  existingDeals = EMPTY_ARRAY,
  onSuccess,
}) {
  const [selectedIds, setSelectedIds] = useState(EMPTY_ARRAY);
  const [selectedStageId, setSelectedStageId] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState(null);

  // Fetch all CampaignEmail records for the selected campaign along with CRM deal presence
  const {
    data: rawCampaignLeads,
    isLoading: leadsLoading,
    error: leadsError,
    mutate: mutateCampaignLeads,
  } = useSWR(
    open && campaignId
      ? `/api/contacts?campaign=${campaignId}&includeCrmDeals=true`
      : null,
    fetcher,
  );

  const campaignLeads = Array.isArray(rawCampaignLeads)
    ? rawCampaignLeads
    : EMPTY_ARRAY;

  // Initialize default stage and reset transient dialog state when opened/closed
  useEffect(() => {
    if (open) {
      setSubmitError((prev) => (prev === null ? prev : null));
      setSelectedStageId((prev) => {
        if (stages.length === 0) return prev === "" ? prev : "";
        if (prev && stages.some((s) => s.id === prev)) return prev;
        return stages[0].id;
      });
    } else {
      setSelectedIds((prev) => (prev.length === 0 ? prev : EMPTY_ARRAY));
      setSearchQuery((prev) => (prev === "" ? prev : ""));
      setSubmitError((prev) => (prev === null ? prev : null));
    }
  }, [open, stages]);

  // Exclude CampaignEmail records that already have an associated CrmDeal
  const availableLeads = useMemo(
    () => filterAvailableCampaignLeads(campaignLeads, existingDeals),
    [campaignLeads, existingDeals],
  );

  const alreadyInCrmCount = Math.max(
    0,
    campaignLeads.length - availableLeads.length,
  );

  // Prune any selected IDs that are no longer available
  useEffect(() => {
    if (!open) return;
    setSelectedIds((prev) => {
      if (prev.length === 0) return prev;
      const availableSet = new Set(availableLeads.map((l) => l.id));
      const next = prev.filter((id) => availableSet.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [availableLeads, open]);

  // Filter selectable list by search query (name or email)
  const filteredLeads = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return availableLeads;
    return availableLeads.filter(
      (lead) =>
        (lead.name || "").toLowerCase().includes(q) ||
        (lead.email || "").toLowerCase().includes(q),
    );
  }, [availableLeads, searchQuery]);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);

  const allFilteredSelected =
    filteredLeads.length > 0 &&
    filteredLeads.every((lead) => selectedSet.has(lead.id));

  const toggleLead = (leadId) => {
    setSubmitError(null);
    setSelectedIds((prev) =>
      prev.includes(leadId)
        ? prev.filter((id) => id !== leadId)
        : [...prev, leadId],
    );
  };

  const handleToggleAllFiltered = () => {
    setSubmitError(null);
    const filteredIds = filteredLeads.map((l) => l.id);
    if (allFilteredSelected) {
      const filteredSet = new Set(filteredIds);
      setSelectedIds((prev) => prev.filter((id) => !filteredSet.has(id)));
    } else {
      setSelectedIds((prev) => [...new Set([...prev, ...filteredIds])]);
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (selectedIds.length === 0 || !selectedStageId || !campaignId) return;

    setSubmitting(true);
    setSubmitError(null);

    try {
      if (selectedIds.length === 1) {
        const selectedLead = availableLeads.find((l) => l.id === selectedIds[0]);
        if (!selectedLead) {
          setSubmitError("Selected lead is no longer available.");
          setSubmitting(false);
          return;
        }

        const res = await post("/api/crm/deals/create-for-lead", {
          arg: {
            campaign: campaignId,
            leadId: selectedLead.id,
            email: selectedLead.email,
            stageId: selectedStageId,
          },
        });

        toast.success(
          `Added ${selectedLead.name || selectedLead.email} to CRM pipeline`,
        );
        await mutateCampaignLeads();
        onSuccess?.(res);
      } else {
        const res = await post("/api/crm/deals/bulk-create", {
          arg: {
            campaign: campaignId,
            leadIds: selectedIds,
            stageId: selectedStageId,
          },
        });

        const createdCount = res?.created ?? selectedIds.length;
        const skippedCount = res?.skipped ?? 0;
        const successMsg =
          skippedCount > 0
            ? `Added ${createdCount} lead(s) to CRM (${skippedCount} already had a deal)`
            : `Added ${createdCount} lead(s) to CRM pipeline`;

        toast.success(successMsg);
        await mutateCampaignLeads();
        onSuccess?.(res);
      }

      setSelectedIds([]);
      setSearchQuery("");
      setOpen(false);
    } catch (error) {
      const msg =
        error?.response?.data?.message ||
        error?.message ||
        "Failed to add selected leads to CRM.";
      setSubmitError(msg);
      toast.error(msg);

      if (error?.response?.status === 409) {
        await mutateCampaignLeads();
        onSuccess?.();
      }
    } finally {
      setSubmitting(false);
    }
  };

  const currentStage = stages.find((s) => s.id === selectedStageId);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent className="sm:max-w-[540px] bg-white">
        <DialogHeader>
          <div className="flex items-center gap-2">
            <Users className="w-5 h-5" />
            <DialogTitle>Add Existing Leads</DialogTitle>
          </div>
          <DialogDescription>
            Select campaign leads that are not yet in the CRM pipeline and assign
            them to an initial stage.
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="space-y-4">
          {/* Initial CRM Stage selector */}
          <div className="space-y-1.5">
            <Label htmlFor="initial-crm-stage">Initial CRM Stage</Label>
            <Select
              value={selectedStageId}
              onValueChange={(value) => {
                setSelectedStageId(value);
                setSubmitError(null);
              }}
              disabled={stages.length === 0 || submitting}
            >
              <SelectTrigger
                id="initial-crm-stage"
                className="border-black shadow-[2px_2px_0px_0px_rgba(0,0,0,1)]"
              >
                <div className="flex items-center gap-2">
                  {currentStage && (
                    <span
                      className="w-2.5 h-2.5 rounded-full border border-black shrink-0"
                      style={{
                        backgroundColor: currentStage.color || "#6B7280",
                      }}
                    />
                  )}
                  <SelectValue placeholder="Select initial stage" />
                </div>
              </SelectTrigger>
              <SelectContent className="border-black shadow-[2px_2px_0px_0px_rgba(0,0,0,1)]">
                {stages.map((stage) => (
                  <SelectItem key={stage.id} value={stage.id}>
                    <div className="flex items-center gap-2">
                      <span
                        className="w-2.5 h-2.5 rounded-full shrink-0"
                        style={{ backgroundColor: stage.color || "#6B7280" }}
                      />
                      <span>{stage.name}</span>
                    </div>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {/* Search & Selection summary */}
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs text-gray-600">
              <span>
                Available Campaign Leads ({availableLeads.length})
                {alreadyInCrmCount > 0 && (
                  <span className="text-gray-400">
                    {" "}
                    &middot; {alreadyInCrmCount} already in CRM
                  </span>
                )}
              </span>
              {selectedIds.length > 0 && (
                <span className="font-semibold text-black">
                  {selectedIds.length} selected
                </span>
              )}
            </div>

            <div className="relative">
              <Search className="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
              <Input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search leads by name or email..."
                className="pl-9 border-black shadow-[2px_2px_0px_0px_rgba(0,0,0,1)]"
                disabled={leadsLoading || submitting}
              />
            </div>
          </div>

          {/* Selectable leads list */}
          <div className="border border-black shadow-[2px_2px_0px_0px_rgba(0,0,0,1)] bg-white">
            {filteredLeads.length > 0 && (
              <div className="flex items-center justify-between px-3 py-2 border-b border-black bg-gray-50 text-xs">
                <label className="flex items-center gap-2 cursor-pointer select-none font-medium">
                  <Checkbox
                    checked={allFilteredSelected}
                    onCheckedChange={handleToggleAllFiltered}
                    disabled={submitting}
                  />
                  <span>
                    {allFilteredSelected ? "Deselect all" : "Select all"} (
                    {filteredLeads.length})
                  </span>
                </label>
                {selectedIds.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setSelectedIds([])}
                    className="text-gray-500 hover:text-black underline"
                    disabled={submitting}
                  >
                    Clear selection
                  </button>
                )}
              </div>
            )}

            <div className="max-h-[250px] overflow-y-auto divide-y divide-gray-200">
              {leadsLoading ? (
                <div className="py-10 text-center text-sm text-gray-500">
                  Loading campaign leads...
                </div>
              ) : leadsError ? (
                <div className="py-10 px-4 text-center text-sm text-red-600">
                  Failed to load campaign leads. Please try again.
                </div>
              ) : campaignLeads.length === 0 ? (
                <div className="py-10 px-4 text-center text-sm text-gray-500">
                  No existing campaign leads found.
                </div>
              ) : availableLeads.length === 0 ? (
                <div className="py-10 px-4 text-center text-sm text-gray-500">
                  All campaign leads have already been added to CRM.
                </div>
              ) : filteredLeads.length === 0 ? (
                <div className="py-10 px-4 text-center text-sm text-gray-500">
                  No leads match &ldquo;{searchQuery}&rdquo;.
                </div>
              ) : (
                filteredLeads.map((lead) => {
                  const isChecked = selectedSet.has(lead.id);
                  return (
                    <label
                      key={lead.id}
                      className={`flex items-center justify-between gap-3 px-3 py-2.5 cursor-pointer transition-colors ${
                        isChecked ? "bg-gray-100" : "hover:bg-gray-50"
                      }`}
                    >
                      <div className="flex items-center gap-3 min-w-0 flex-1">
                        <Checkbox
                          checked={isChecked}
                          onCheckedChange={() => toggleLead(lead.id)}
                          disabled={submitting}
                        />
                        <div className="min-w-0 flex-1">
                          <p className="text-sm font-medium text-black truncate">
                            {lead.name || "Unnamed Lead"}
                          </p>
                          <p className="text-xs text-gray-500 truncate">
                            {lead.email || "-"}
                          </p>
                        </div>
                      </div>
                      <span className="text-[10px] font-medium uppercase px-1.5 py-0.5 border border-gray-300 bg-white text-gray-600 shrink-0">
                        {lead.status || "PENDING"}
                      </span>
                    </label>
                  );
                })
              )}
            </div>
          </div>

          {submitError && (
            <div className="flex items-start gap-2 p-2.5 border border-red-600 bg-red-50 text-red-800 text-xs">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5 text-red-600" />
              <span>{submitError}</span>
            </div>
          )}

          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setOpen(false)}
              disabled={submitting}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              disabled={
                submitting ||
                selectedIds.length === 0 ||
                !selectedStageId
              }
            >
              {submitting
                ? "Adding..."
                : selectedIds.length > 1
                  ? `Add ${selectedIds.length} Leads to CRM`
                  : "Add to CRM"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
