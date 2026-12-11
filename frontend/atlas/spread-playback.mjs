const SEED_AREA_HA = 0.81;  // The 90 m start cell.

export function spreadAreaAt(byHour, minutes) {
  // Interpolate between the burned area at the beginning and end of the hour.
  if (!byHour.length) return null;
  const hour = Math.floor(minutes / 60);
  const before = hour === 0 ? SEED_AREA_HA : byHour[Math.min(hour, byHour.length) - 1];
  const after = byHour[Math.min(hour, byHour.length - 1)];
  return before + (after - before) * (minutes / 60 - hour);
}
