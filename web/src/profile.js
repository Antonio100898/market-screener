// The sector-based applicability profile, as the table badge and the detail pill show it.
const PROFILE = {
  OPERATING: { short: "Operating", label: "Industrial-style operating business" },
  UTILITY: { short: "Utility", label: "Public utility" },
  FINANCIAL: { short: "Financial", label: "Financial / real-estate structure" },
  SPECIAL: { short: "Special", label: "Special structure" },
  REVIEW: { short: "Review", label: "Manual applicability review" },
};

export const profileMeta = (row) => PROFILE[row.graham_profile] ?? PROFILE.REVIEW;
