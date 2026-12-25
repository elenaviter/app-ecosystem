import { createAsyncThunk, createSlice } from '@reduxjs/toolkit';
import { getOp, postOp } from '../../api/client';
import type { ControlCardsListResult, MigrationReport } from './controlCardsModel';

export interface ControlCardsState {
  list: ControlCardsListResult | null;
  loading: boolean;
  error: string;
  report: MigrationReport | null;
  /** The digest of the dry run on screen; an apply sends exactly this. */
  reviewedDigest: string;
  busy: boolean;
  migrationError: string;
}

const initialState: ControlCardsState = {
  list: null,
  loading: true,
  error: '',
  report: null,
  reviewedDigest: '',
  busy: false,
  migrationError: '',
};

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export const loadControlCards = createAsyncThunk<ControlCardsListResult, void, { rejectValue: string }>(
  'controlCards/load',
  async (_arg, { rejectWithValue }) => {
    try {
      return await getOp<ControlCardsListResult>('control_cards_list');
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export const dryRunMigration = createAsyncThunk<MigrationReport, void, { rejectValue: string }>(
  'controlCards/dryRun',
  async (_arg, { rejectWithValue }) => {
    try {
      return await postOp<MigrationReport>('descriptor_controls_migrate', {});
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

export const applyMigration = createAsyncThunk<MigrationReport, string, { rejectValue: string }>(
  'controlCards/apply',
  async (digest, { rejectWithValue }) => {
    try {
      return await postOp<MigrationReport>('descriptor_controls_migrate', { apply: true, expected_digest: digest });
    } catch (e) {
      return rejectWithValue(message(e));
    }
  },
);

const slice = createSlice({
  name: 'controlCards',
  initialState,
  reducers: {},
  extraReducers: (builder) => {
    builder
      .addCase(loadControlCards.pending, (state) => {
        state.loading = true;
        state.error = '';
      })
      .addCase(loadControlCards.fulfilled, (state, action) => {
        state.loading = false;
        if (action.payload.ok === false) {
          state.error = action.payload.error || 'Failed to load Control Cards';
          return;
        }
        state.list = action.payload;
      })
      .addCase(loadControlCards.rejected, (state, action) => {
        state.loading = false;
        state.error = action.payload ?? 'Failed to load Control Cards';
      })
      .addCase(dryRunMigration.pending, (state) => {
        state.busy = true;
        state.migrationError = '';
        state.reviewedDigest = '';
      })
      .addCase(dryRunMigration.fulfilled, (state, action) => {
        state.busy = false;
        state.report = action.payload;
        state.reviewedDigest = action.payload.ok === true ? action.payload.report_digest ?? '' : '';
      })
      .addCase(dryRunMigration.rejected, (state, action) => {
        state.busy = false;
        state.migrationError = action.payload ?? 'The dry run failed';
      })
      .addCase(applyMigration.pending, (state) => {
        state.busy = true;
        state.migrationError = '';
      })
      .addCase(applyMigration.fulfilled, (state, action) => {
        state.busy = false;
        state.report = action.payload;
        // Applied or refused, the reviewed dry run is spent: another apply needs a new one.
        state.reviewedDigest = '';
      })
      .addCase(applyMigration.rejected, (state, action) => {
        state.busy = false;
        state.reviewedDigest = '';
        state.migrationError = action.payload ?? 'The apply failed';
      });
  },
});

export default slice.reducer;
