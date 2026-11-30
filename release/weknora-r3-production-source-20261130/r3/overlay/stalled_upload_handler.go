package handler

import (
	"context"
	"net/http"

	"github.com/Tencent/WeKnora/internal/errors"
	"github.com/Tencent/WeKnora/internal/logger"
	"github.com/Tencent/WeKnora/internal/types"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

type stalledUploadRecovery interface {
	RecoverStalledUpload(context.Context, string, string, string, int64) (*types.Knowledge, error)
}

// RecoverStalledUpload is a distinct route so an older replica cannot accept
// an unguarded reparse if the operator connects to the wrong Pod.
func (h *KnowledgeHandler) RecoverStalledUpload(c *gin.Context) {
	if !types.IsSystemAdminFromContext(c.Request.Context()) {
		c.Error(errors.NewForbiddenError("system administrator required"))
		return
	}
	id, err := uuid.Parse(c.Param("id"))
	if err != nil || id == uuid.Nil || id.String() != c.Param("id") {
		c.Error(errors.NewBadRequestError("invalid knowledge ID"))
		return
	}
	request := struct {
		KB            string `json:"kb_id" binding:"required,uuid"`
		Status        string `json:"parse_status" binding:"required,oneof=pending processing finalizing failed"`
		UpdatedMicros int64  `json:"updated_at_micros" binding:"required,gt=0"`
	}{}
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, 4096)
	if err := c.ShouldBindJSON(&request); err != nil {
		c.Error(errors.NewBadRequestError("invalid stalled upload revision"))
		return
	}
	_, ctx, err := h.resolveKnowledgeAndValidateKBAccess(c, id.String(), types.OrgRoleEditor)
	if err != nil {
		c.Error(err)
		return
	}
	service, ok := h.kgService.(stalledUploadRecovery)
	if !ok {
		c.Error(errors.NewInternalServerError("guarded upload recovery unavailable"))
		return
	}
	k, err := service.RecoverStalledUpload(ctx, id.String(), request.KB, request.Status, request.UpdatedMicros)
	if err != nil {
		if e, ok := errors.IsAppError(err); ok {
			c.Error(e)
			return
		}
		logger.Errorf(ctx, "guarded upload recovery failed: %v", err)
		c.Error(errors.NewInternalServerError("guarded upload recovery failed"))
		return
	}
	guard := "stalled-upload-v1"
	if request.Status == types.ParseStatusFailed {
		guard = "failed-upload-v1"
	}
	c.JSON(http.StatusOK, gin.H{"success": true, "data": gin.H{"id": k.ID, "guard": guard}})
}
