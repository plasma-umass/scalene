export function unescapeUnicode(s: string): string {
  return s.replace(/\\u([\dA-F]{4})/gi, function (_match, p1: string) {
    return String.fromCharCode(parseInt(p1, 16));
  });
}

export function countSpaces(str: string): number {
  // Use a regular expression to match any whitespace character at the start of the string
  const match = str.match(/^\s+/);

  // If there was a match, return the length of the match
  if (match) {
    return match[0].length;
  }

  // Otherwise, return 0
  return 0;
}

export function memory_consumed_str(size_in_mb: number): string {
  // Return a string corresponding to amount of memory consumed.
  const gigabytes = Math.floor(size_in_mb / 1024);
  const terabytes = Math.floor(gigabytes / 1024);
  if (terabytes > 0) {
    return `${(size_in_mb / 1048576).toFixed(0)}T`;
  } else if (gigabytes > 0) {
    return `${(size_in_mb / 1024).toFixed(0)}G`;
  } else {
    return `${size_in_mb.toFixed(0)}M`;
  }
}

export function time_consumed_str(time_in_ms: number): string {
  // Round once, to the precision shown (whole milliseconds), then split, so
  // carries reach minutes and hours. Rounding each field separately showed
  // 1 h 31 m 55 s as "1h:32m:55.125s" and 119999.6 ms as "1m:60.000s".
  // (Same fix as ScaleneJSON.time_consumed_str in scalene_json.py, #1173.)
  const total = Math.round(time_in_ms);
  if (total < 1000) {
    return `${total}ms`;
  }
  const hours = Math.floor(total / 3600000);
  const minutes = Math.floor((total % 3600000) / 60000);
  const seconds = ((total % 60000) / 1000).toFixed(3);
  if (hours > 0) {
    return `${hours}h:${minutes}m:${seconds}s`;
  }
  if (minutes > 0) {
    return `${minutes}m:${seconds}s`;
  }
  return `${seconds}s`;
}
